"""Django continues to own discovery, execution, transactions and worker databases."""

import sys
from contextlib import ExitStack, contextmanager, nullcontext
from functools import partial
from pathlib import Path
from time import perf_counter_ns
from unittest.mock import patch

from django.db import connections
from django.test import TestCase
from django.test.runner import DiscoverRunner, ParallelTestSuite, RemoteTestRunner
from django.test.utils import iter_test_cases

from djangocord._artifacts import load_history, save_history, write_report
from djangocord._native import Recorder, render, summarize


def _class_name(test):
    cls = type(test)
    return f"{cls.__module__}.{cls.__qualname__}"


def _instrument(test, recorder):
    original = test._callSetUp
    name = _class_name(test)
    eligible = isinstance(test, TestCase)

    def measured():
        recorder.begin(name, eligible)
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
            if hasattr(test, "_callSetUp"):
                hooks.enter_context(_instrument(test, recorder))
        yield recorder


def _migrations(enabled):
    if not enabled:
        return nullcontext()
    from djangocord.migrate import accelerated

    return accelerated(forward=True)


class _RemoteRunner(RemoteTestRunner):
    def __init__(self, *, profile, migrate, **kwargs):
        super().__init__(**kwargs)
        self.profile = profile
        self.migrate = migrate

    def run(self, test):
        with (
            _migrations(self.migrate),
            _record(test) if self.profile else nullcontext() as recorder,
        ):
            start = perf_counter_ns()
            result = super().run(test)
            duration = perf_counter_ns() - start
        result.events.append(("djangocord", duration, recorder.snapshot() if recorder else None))
        return result


class _ParallelSuite(ParallelTestSuite):
    def configure(self, profile, migrate):
        self.runner_class = partial(_RemoteRunner, profile=profile, migrate=migrate)
        self.batches = []
        self.times = []

    def handle_event(self, result, tests, event):
        if event[0] != "djangocord":
            return super().handle_event(result, tests, event)
        _, duration, batch = event
        if tests:
            self.times.append((_class_name(tests[0]), len(tests), duration))
        if batch is not None:
            self.batches.append(batch)


class FastMixin:
    """Use with an existing DiscoverRunner that uses Django's standard parallel suite."""

    parallel_test_suite = _ParallelSuite
    profile_by_default = False
    default_history = ".djangocord/django-history.json"

    @classmethod
    def add_arguments(cls, parser):
        super().add_arguments(parser)
        parser.add_argument("--cord-report", metavar="FILE", help="Profile test setup and SQL.")
        parser.add_argument(
            "--cord-migrate",
            action="store_true",
            help="Accelerate supported test database migrations.",
        )
        history = parser.add_mutually_exclusive_group()
        history.add_argument(
            "--cord-history", metavar="FILE", help="Save and reuse parallel test class timings."
        )
        history.add_argument(
            "--no-cord-history",
            action="store_true",
            help="Keep normal order and disable timing history.",
        )

    def __init__(
        self,
        *args,
        cord_report=None,
        cord_migrate=False,
        cord_history=None,
        no_cord_history=False,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)
        self.cord_report = cord_report
        self.cord_migrate = cord_migrate
        self.cord_history = None if no_cord_history else cord_history or self.default_history
        if (
            self.cord_report
            and self.cord_history
            and Path(self.cord_report).resolve() == Path(self.cord_history).resolve()
        ):
            raise ValueError("Use different files for --cord-history and --cord-report")

    def setup_databases(self, **kwargs):
        with _migrations(self.cord_migrate):
            return super().setup_databases(**kwargs)

    def _schedule(self, suite):
        history = load_history(self.cord_history, "django")
        if history is None or self.reverse or self.shuffle is not False:
            return history
        groups = []
        for subsuite in suite.subsuites:
            first = next(iter(subsuite))
            # Django puts discovery errors before all TestCase groups.
            if type(first).__name__ == "_FailedTest":
                return history
            band = next(
                (i for i, cls in enumerate(self.reorder_by) if isinstance(first, cls)),
                len(self.reorder_by),
            )
            groups.append((_class_name(first), subsuite.countTestCases(), band))
        order, old, new, known = history.plan(groups, suite.processes)
        if new < old:
            suite.subsuites = [suite.subsuites[i] for i in order]
            self.log(
                f"DjangoCord scheduled {len(order)} classes using {known} timings "
                f"(estimated worker time {old / 1e9:.3f}s to {new / 1e9:.3f}s)."
            )
        return history

    def run_suite(self, suite, **kwargs):
        profile = self.profile_by_default or bool(self.cord_report)
        tests = [test.id() for test in iter_test_cases(suite)] if profile else []
        if isinstance(suite, _ParallelSuite):
            history = self._schedule(suite)
            suite.configure(profile, self.cord_migrate)
            start = perf_counter_ns()
            result = super().run_suite(suite, **kwargs)
            elapsed = perf_counter_ns() - start
            batches = suite.batches
            if (
                result.wasSuccessful()
                and len(suite.times) == len(suite.subsuites)
                and sum(n for _, n, _ in suite.times) == result.testsRun
            ):
                save_history(self.cord_history, history, suite.times)
        else:
            with (
                _migrations(self.cord_migrate),
                _record(suite) if profile else nullcontext() as recorder,
            ):
                start = perf_counter_ns()
                result = super().run_suite(suite, **kwargs)
                elapsed = perf_counter_ns() - start
            batches = [recorder.snapshot()] if profile else []
        if profile:
            report = summarize(
                batches,
                elapsed,
                tests,
                result.testsRun,
                result.wasSuccessful(),
                [test.id() for test, _ in result.skipped],
                [test.id() for test, _ in result.expectedFailures],
            )
            if self.cord_report:
                write_report(self.cord_report, report)
            if self.verbosity:
                print(render(report, 10), file=sys.stderr, end="")
        return result


class ProfileMixin(FastMixin):
    """Enable SQL and setup profiling. Leave order alone unless a history is requested."""

    profile_by_default = True
    default_history = None


class FastRunner(FastMixin, DiscoverRunner):
    """Balance parallel classes using previous successful runs."""


class ProfileRunner(ProfileMixin, DiscoverRunner):
    """Profile both serial and parallel Django tests."""
