"""Keep Django in charge of test execution, transaction boundaries and worker databases."""

import os
import sys
from contextlib import ExitStack, contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import perf_counter_ns
from unittest.mock import patch

from django.db import connections
from django.test import TestCase
from django.test.runner import DiscoverRunner, ParallelTestSuite, RemoteTestRunner
from django.test.utils import iter_test_cases

from djangocord._native import Recorder, render, summarize


def _instrument(test, recorder):
    original = test._callSetUp
    cls = type(test)
    name = f"{cls.__module__}.{cls.__qualname__}"

    def measured():
        recorder.begin(name, issubclass(cls, TestCase))
        completed = False
        try:
            original()
            completed = True
        finally:
            recorder.end(completed)

    return patch.object(test, "_callSetUp", measured)


@contextmanager
def _record(suite):
    recorder = Recorder()

    with ExitStack() as hooks:
        for alias in connections:
            hooks.enter_context(connections[alias].execute_wrapper(recorder))
        for test in iter_test_cases(suite):
            hooks.enter_context(_instrument(test, recorder))
        yield recorder


class _RemoteRunner(RemoteTestRunner):
    def run(self, test):
        with _record(test) as recorder:
            result = super().run(test)
        result.events.append(("djangocord", recorder.snapshot()))
        return result


class _ParallelSuite(ParallelTestSuite):
    runner_class = _RemoteRunner

    def handle_event(self, result, tests, event):
        if event[0] == "djangocord":
            self.batches.append(event[1])
        else:
            super().handle_event(result, tests, event)


def _write_report(path, contents):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as new:
        try:
            new.write(contents)
            new.write("\n")
            new.close()
            os.replace(new.name, path)
        finally:
            Path(new.name).unlink(missing_ok=True)


class ProfileMixin:
    """Combine with an existing DiscoverRunner without replacing its setup or discovery."""

    parallel_test_suite = _ParallelSuite

    @classmethod
    def add_arguments(cls, parser):
        super().add_arguments(parser)
        parser.add_argument("--cord-report", metavar="FILE", help="Save a DjangoCord JSON profile.")

    def __init__(self, *args, cord_report=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.cord_report = cord_report

    def run_suite(self, suite, **kwargs):
        tests = [test.id() for test in iter_test_cases(suite)]
        start = perf_counter_ns()
        if isinstance(suite, _ParallelSuite):
            suite.batches = []
            result = super().run_suite(suite, **kwargs)
            batches = suite.batches
        else:
            with _record(suite) as recorder:
                result = super().run_suite(suite, **kwargs)
            batches = [recorder.snapshot()]
        report = summarize(
            batches,
            perf_counter_ns() - start,
            tests,
            result.testsRun,
            result.wasSuccessful(),
            [test.id() for test, _ in result.skipped],
            [test.id() for test, _ in result.expectedFailures],
        )
        if self.cord_report:
            _write_report(self.cord_report, report)
        if self.verbosity:
            print(render(report, 10), file=sys.stderr, end="")
        return result


class ProfileRunner(ProfileMixin, DiscoverRunner):
    """Profile both serial and parallel Django tests."""
