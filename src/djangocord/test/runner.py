"""Django continues to own discovery, execution, transactions and worker databases."""

import sys
from contextlib import ExitStack, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from time import perf_counter_ns
from unittest import TestResult
from unittest.mock import patch

from django.db import connections
from django.test import TestCase
from django.test.runner import DiscoverRunner, ParallelTestSuite, RemoteTestResult, RemoteTestRunner

from djangocord._artifacts import load_history, save_history, write_report
from djangocord._native import Recorder, render, summarize

_active_profile = ContextVar("djangocord_test_profile", default=None)


def _class_name(test):
    cls = type(test)
    return f"{cls.__module__}.{cls.__qualname__}"


@contextmanager
def _instrument(test, recorder):
    original = test._callSetUp
    name = _class_name(test)
    eligible = isinstance(test, TestCase)

    def measured():
        # Restore before entering user code. A failing subtest can cause Django
        # to pickle the test instance, even from inside setUp itself.
        hook.close()
        recorder.begin(name, eligible)
        completed = False
        try:
            original()
            completed = True
        finally:
            recorder.end(completed)

    with ExitStack() as hook:
        hook.enter_context(patch.object(test, "_callSetUp", measured))
        yield


@contextmanager
def _record():
    recorder = Recorder()
    with ExitStack() as hooks, ExitStack() as setup:
        for alias in connections:
            hooks.enter_context(connections[alias].execute_wrapper(recorder))
        # Keep the recorder and cleanup hooks off the pickled worker result.
        token = _active_profile.set((recorder, setup))
        try:
            yield recorder
        finally:
            _active_profile.reset(token)


def _migrations(enabled):
    if not enabled:
        return nullcontext()
    from djangocord.migrate import accelerated

    return accelerated(forward=True)


class _ExecutedTests:
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._cord_ids = []

    def startTest(self, test):
        super().startTest(test)
        self._cord_ids.append(test.id())
        profile = _active_profile.get()
        if profile is not None and hasattr(test, "_callSetUp"):
            recorder, setup = profile
            setup.enter_context(_instrument(test, recorder))

    def stopTest(self, test):
        # Skipped tests may never call _callSetUp.
        profile = _active_profile.get()
        if profile is not None:
            _, setup = profile
            setup.close()
        super().stopTest(test)


class _RemoteResult(_ExecutedTests, RemoteTestResult):
    pass


class _RemoteRunner(RemoteTestRunner):
    def __init__(self, *, profile, migrate, **kwargs):
        super().__init__(**kwargs)
        self.profile = profile
        self.migrate = migrate
        if profile:
            self.resultclass = _RemoteResult

    def run(self, test):
        with (
            _migrations(self.migrate),
            _record() if self.profile else nullcontext() as recorder,
        ):
            start = perf_counter_ns()
            result = super().run(test)
            duration = perf_counter_ns() - start
        ids = result._cord_ids if self.profile else ()
        result.events.append(
            ("djangocord", duration, recorder.snapshot() if recorder else None, ids)
        )
        return result


class _ParallelSuite(ParallelTestSuite):
    def configure(self, profile, migrate):
        self.runner_class = partial(_RemoteRunner, profile=profile, migrate=migrate)
        self.batches = []
        self.times = []
        self.executed = []

    def handle_event(self, result, tests, event):
        if event[0] != "djangocord":
            return super().handle_event(result, tests, event)
        _, duration, batch, ids = event
        self.executed.extend(ids)
        if tests:
            self.times.append((_class_name(tests[0]), len(tests), duration))
        if batch is not None:
            self.batches.append(batch)


@dataclass
class _Run:
    phase_ns: dict[str, int] = field(default_factory=dict)
    database_migrations: object = None
    timing_sample: tuple | None = None
    profile_args: dict | None = None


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
        self._cord_run = None
        self.cord_report = cord_report
        self.cord_migrate = cord_migrate
        self.cord_history = None if no_cord_history else cord_history or self.default_history
        if (
            self.cord_report
            and self.cord_history
            and Path(self.cord_report).resolve() == Path(self.cord_history).resolve()
        ):
            raise ValueError("Use different files for --cord-history and --cord-report")

    @property
    def _cord_profile_enabled(self):
        return self.profile_by_default or bool(self.cord_report)

    def run_tests(self, *args, **kwargs):
        # Wait for Django's final result, including database teardown, before
        # committing timings. A teardown exception must leave old files alone.
        run = self._cord_run = _Run()
        start = perf_counter_ns()
        try:
            failures = super().run_tests(*args, **kwargs)
        finally:
            self._cord_run = None
        run.phase_ns["runner"] = perf_counter_ns() - start
        self._cord_publish(run, successful=not failures)
        return failures

    @contextmanager
    def _cord_measure(self, name):
        run = self._cord_run
        if run is None or not self._cord_profile_enabled:
            yield
            return
        start = perf_counter_ns()
        try:
            yield
        finally:
            run.phase_ns[name] = run.phase_ns.get(name, 0) + perf_counter_ns() - start

    def build_suite(self, *args, **kwargs):
        with self._cord_measure("discovery"):
            return super().build_suite(*args, **kwargs)

    def setup_databases(self, *args, **kwargs):
        with self._cord_measure("database_setup"), _migrations(self.cord_migrate) as stats:
            if self._cord_run is not None:
                self._cord_run.database_migrations = stats
            return super().setup_databases(*args, **kwargs)

    def run_checks(self, *args, **kwargs):
        with self._cord_measure("checks"):
            return super().run_checks(*args, **kwargs)

    def teardown_databases(self, *args, **kwargs):
        with self._cord_measure("database_teardown"):
            return super().teardown_databases(*args, **kwargs)

    def get_test_runner_kwargs(self):
        kwargs = super().get_test_runner_kwargs()
        if self._cord_profile_enabled and "resultclass" in kwargs:
            base = kwargs["resultclass"] or getattr(self.test_runner, "resultclass", None)
            if isinstance(base, type) and issubclass(base, TestResult):
                # Preserve the project's result handling, including debug SQL.
                class ObservedResult(_ExecutedTests, base):
                    pass

                kwargs["resultclass"] = ObservedResult
        return kwargs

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
        run = self._cord_run or _Run()
        profile = self._cord_profile_enabled
        expected = suite.countTestCases() if profile else 0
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
                run.timing_sample = (history, suite.times)
        else:
            with (
                _migrations(self.cord_migrate),
                _record() if profile else nullcontext() as recorder,
            ):
                start = perf_counter_ns()
                result = super().run_suite(suite, **kwargs)
                elapsed = perf_counter_ns() - start
            batches = [recorder.snapshot()] if profile else []
        if profile:
            # Django replays worker events by index. Reject a mismatch between
            # the tests that actually ran and the IDs used to replay outcomes.
            observed = getattr(result, "_cord_ids", None)
            tests = suite.executed if isinstance(suite, _ParallelSuite) else observed or []
            verified = observed == tests and len(tests) == result.testsRun == expected
            if not verified:
                run.timing_sample = None
            if self._cord_run is not None:
                run.phase_ns["suite"] = elapsed
            run.profile_args = {
                "batches": batches,
                "elapsed_ns": elapsed,
                "tests": tests,
                "ran": result.testsRun,
                "successful": result.wasSuccessful() and verified,
                "skipped": [test.id() for test, _ in result.skipped],
                "expected_failures": [test.id() for test, _ in result.expectedFailures],
            }
        if self._cord_run is None:
            # Standalone callers may invoke run_suite() without run_tests().
            self._cord_publish(run, successful=result.wasSuccessful())
        return result

    def _cord_publish(self, run, *, successful):
        if run.profile_args is not None:
            run.profile_args["successful"] &= successful
            report = summarize(
                **run.profile_args,
                phase_ns=run.phase_ns,
                database_migrations=run.database_migrations,
            )
            if self.cord_report:
                write_report(self.cord_report, report)
            if self.verbosity:
                print(render(report, 10), file=sys.stderr, end="")
        if successful and run.timing_sample is not None:
            save_history(self.cord_history, *run.timing_sample)


class ProfileMixin(FastMixin):
    """Enable SQL and setup profiling. Leave order alone unless a history is requested."""

    profile_by_default = True
    default_history = None


class FastRunner(FastMixin, DiscoverRunner):
    """Balance parallel classes using previous successful runs."""


class ProfileRunner(ProfileMixin, DiscoverRunner):
    """Profile both serial and parallel Django tests."""
