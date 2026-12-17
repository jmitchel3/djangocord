"""Opt in with pytest -p djangocord.pytest. There is no global plugin registration."""

import re
from collections import Counter
from contextlib import ExitStack
from pathlib import Path
from time import perf_counter_ns

import pytest

from ._artifacts import load_history, save_history, write_report
from ._native import Recorder, render, summarize

_pending = pytest.StashKey()


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_cmdline_main(config):
    # Only the command result includes changes from all session-finish wrappers.
    # An exception escaping the command must leave the previous artifacts alone.
    status = yield
    publish = config.stash.get(_pending, None)
    if publish is not None:
        publish(status)
    return status


def pytest_addoption(parser):
    group = parser.getgroup("djangocord")
    group.addoption("--cord-report", metavar="FILE", help="Record SQL and fixture setup costs.")
    group.addoption(
        "--cord-migrate", action="store_true", help="Accelerate supported test database migrations."
    )
    group.addoption(
        "--cord-history",
        metavar="FILE",
        help="Save timings for xdist loadfile or loadscope scheduling.",
    )


def pytest_configure(config):
    report = config.getoption("cord_report")
    history = config.getoption("cord_history")
    migrate = config.getoption("cord_migrate")
    if not any((report, history, migrate)) or config.option.collectonly:
        return
    if report and history and Path(report).resolve() == Path(history).resolve():
        raise pytest.UsageError("Use separate DjangoCord report and history files.")
    config.pluginmanager.register(_Session(config, report, history, migrate))


def _scheduler(base, config, log, history):
    # Let xdist validate collections, split node IDs, reorder by item count
    # and recover failed workers. Adjust its existing queue exactly once.
    class Timed(base):
        planned = False

        def _assign_work_unit(self, node):
            if not self.planned:
                self.planned = True
                names = list(self.workqueue)
                groups = [(name, len(self.workqueue[name]), 0) for name in names]
                order, before, after, _ = history.plan(groups, len(self.nodes))
                if after < before:
                    for index in order:
                        self.workqueue.move_to_end(names[index])
                    self.log("DjangoCord reordered", len(order), "units")
            return super()._assign_work_unit(node)

    return Timed(config, log)


class _Session:
    def __init__(self, config, report, history, migrate):
        self.config = config
        self.report = report
        self.migrate = migrate
        self.worker = hasattr(config, "workerinput")
        self.dist = config.getoption("dist", default="no")
        self.mode = "loadscope" if self.dist == "loadscope" else "loadfile"
        self.path = history
        self.history = None if self.worker else load_history(history, "pytest-" + self.mode)
        self.recorder = None
        self.recording = False
        self.nodes = 0
        self.batches = []
        self.failed_worker = False
        self.failed_subtest = False
        self.collected = []
        self.each_expected = Counter()
        self.started = []
        self.finished = []
        self.skipped = []
        self.xfailed = []
        self.times = Counter()
        self.sizes = Counter()

    def pytest_sessionstart(self, session):
        self.start = perf_counter_ns()
        if self.migrate:
            from .migrate import accelerated

            hooks = ExitStack()
            self.config.add_cleanup(hooks.close)
            hooks.enter_context(accelerated(forward=True))
        if self.report:
            self.recorder = Recorder()

    def pytest_collection_finish(self, session):
        if not self.worker and not self.nodes:
            self.collected = [item.nodeid for item in session.items]

    @pytest.hookimpl(optionalhook=True)
    def pytest_xdist_node_collection_finished(self, node, ids):
        if self.dist == "each":
            # One collected item per worker. Preserve duplicate IDs in the
            # report, but don't let one worker make up for missing work on another.
            self.collected.extend(ids)
            self.each_expected.update((node, nodeid) for nodeid in ids)
        elif not self.nodes:
            self.collected = list(ids)
        elif self.collected != list(ids):
            self.failed_worker = True
        self.nodes += 1

    @pytest.hookimpl(optionalhook=True, tryfirst=True)
    def pytest_xdist_make_scheduler(self, config, log):
        if (
            self.history is None
            or self.dist not in {"loadfile", "loadscope"}
            or not config.getoption("loadscopereorder", default=True)
        ):
            return None
        # Both the dispatch model and _assign_work_unit depend on xdist internals.
        import xdist

        version = getattr(xdist, "__version__", "unknown")
        if not re.fullmatch(r"3\.[89]\.\d+", version):
            terminal = config.pluginmanager.getplugin("terminalreporter")
            if terminal:
                terminal.write_line(
                    f"DjangoCord is using the default order for pytest-xdist {version}. "
                    "Timing-based scheduling supports xdist 3.8 and 3.9."
                )
            return None
        from xdist.scheduler import LoadFileScheduling, LoadScopeScheduling

        base = LoadScopeScheduling if self.mode == "loadscope" else LoadFileScheduling
        return _scheduler(base, config, log, self.history)

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_protocol(self, item):
        if self.recorder is None:
            return (yield)
        from django.conf import settings
        from django.db import connections

        with ExitStack() as stack:
            if settings.configured:
                for alias in connections:
                    stack.enter_context(connections[alias].execute_wrapper(self.recorder))
            return (yield)

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_fixture_setup(self, fixturedef, request):
        if self.recorder is None or self.recording or fixturedef.scope != "function":
            return (yield)
        module = getattr(fixturedef.func, "__module__", "") or ""
        if module.startswith(("_pytest.", "pytest_django.")):
            return (yield)
        # Nested getfixturevalue calls are charged to the outer fixture once.
        name = f"{fixturedef.baseid or module}::{fixturedef.argname}"
        self.recorder.begin(name, True, True)
        self.recording = True
        completed = False
        try:
            result = yield
            completed = True
            return result
        finally:
            self.recording = False
            self.recorder.end(completed)

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_call(self, item):
        if self.recorder is None or not getattr(item, "cls", None):
            return (yield)
        from django.test import TestCase

        if not isinstance(getattr(item, "instance", None), TestCase):
            return (yield)
        from .test.runner import _instrument

        with _instrument(item.instance, self.recorder):
            return (yield)

    def pytest_runtest_logreport(self, report):
        if self.worker or (not self.report and self.history is None):
            return
        nodeid = report.nodeid
        if report.skipped:
            (self.xfailed if hasattr(report, "wasxfail") else self.skipped).append(nodeid)
        if isinstance(report, getattr(pytest, "SubtestReport", ())):
            # pytest 9 reports the parent call too, including the children's time.
            self.failed_subtest |= report.failed
            return
        item = (getattr(report, "node", None), nodeid) if self.each_expected else nodeid
        if report.when == "setup":
            self.started.append(item)
        if report.when == "call" or (report.when == "setup" and not report.passed):
            self.finished.append(item)
        if self.history is not None:
            key = (
                nodeid.rsplit("::", 1)[0] if self.mode == "loadscope" else nodeid.split("::", 1)[0]
            )
            self.times[key] += int(report.duration * 1e9)
            if report.when == "setup":
                self.sizes[key] += 1

    @pytest.hookimpl(optionalhook=True)
    def pytest_testnodedown(self, node, error):
        batch = getattr(node, "workeroutput", {}).get("djangocord")
        if error or (self.report and batch is None):
            self.failed_worker = True
        if batch:
            self.batches.append(batch)

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_sessionfinish(self):
        # xdist sends workeroutput as its own finish wrapper unwinds.
        if self.worker and self.recorder is not None:
            self.config.workeroutput["djangocord"] = self.recorder.snapshot()
        result = yield
        if not self.worker and (self.history is not None or self.recorder is not None):
            self.config.stash[_pending] = self._publish
        return result

    def _publish(self, exitstatus):
        complete = (
            exitstatus == pytest.ExitCode.OK
            and not self.failed_worker
            and self.started
            and not self.failed_subtest
            and (self.each_expected or Counter(self.collected))
            == Counter(self.started)
            == Counter(self.finished)
        )
        if complete:
            observations = [(name, n, self.times[name]) for name, n in self.sizes.items()]
            save_history(self.path, self.history, observations)
        if self.recorder is None:
            return
        if not self.nodes:
            self.batches.append(self.recorder.snapshot())
        data = summarize(
            self.batches,
            perf_counter_ns() - self.start,
            self.collected,
            len(self.started),
            bool(complete),
            self.skipped,
            self.xfailed,
        )
        write_report(self.report, data)
        terminal = self.config.pluginmanager.getplugin("terminalreporter")
        if terminal:
            terminal.write_line(render(data, 10).rstrip())
