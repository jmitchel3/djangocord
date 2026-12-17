"""Invoke the explicit plugin with real pytest-django and xdist workers."""

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from djangocord._native import History, compare, render

SETTINGS = """
DATABASES = {"default": {"ENGINE":"django.db.backends.sqlite3","NAME":":memory:"}}
INSTALLED_APPS = ["django.contrib.contenttypes"]
SECRET_KEY = "local-test"
USE_TZ = True
"""
EXAMPLE = """
import pytest
from django.contrib.contenttypes.models import ContentType

@pytest.fixture
def row(db):
    return ContentType.objects.create(app_label="bench",model="private-orm-value")

def test_create(row):
    assert row.model == "private-orm-value"

def test_delete(row):
    row.delete()

@pytest.mark.skip(reason="intentional")
def test_skipped():
    pass

@pytest.mark.xfail(strict=True)
def test_expected_failure():
    assert False
"""

UNITTEST = """
from django.contrib.contenttypes.models import ContentType
from django.test import TestCase
class Records(TestCase):
    def setUp(self):
        self.obj=ContentType.objects.create(app_label="bench",model="private-unit-value")
    def test_a(self):
        assert self.obj.pk
    def test_b(self):
        self.obj.delete()
"""


@unittest.skipUnless(
    all(importlib.util.find_spec(package) for package in ["pytest", "pytest_django", "xdist"]),
    "requires djangocord[pytest]",
)
class PytestIntegrationTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        for file, source in [
            ("settings.py", SETTINGS),
            ("test_example.py", EXAMPLE),
            ("test_records.py", UNITTEST),
        ]:
            (self.root / file).write_text(source, encoding="utf-8")

    def execute(self, *args, expected=0, finish_error=False):
        out = self.root / "profile.json"
        out.unlink(missing_ok=True)
        env = {
            **os.environ,
            "DJANGO_SETTINGS_MODULE": "settings",
            "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        }
        env.pop("PYTEST_ADDOPTS", None)
        cmd = [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "pytest_django.plugin",
            "-p",
            "xdist.plugin",
            "-p",
            "djangocord.pytest",
            "--cord-report=profile.json",
            "--cord-migrate",
            "--cord-history=history.json",
            *args,
        ]
        result = subprocess.run(
            cmd, cwd=self.root, env=env, text=True, capture_output=True, timeout=100
        )
        self.output = result.stdout + result.stderr
        self.assertEqual(result.returncode, expected, self.output)
        if finish_error:
            self.assertIn("late finish error", result.stderr)
            self.assertFalse(out.exists())
            return
        report = out.read_text(encoding="utf-8")
        self.assertNotIn("private-orm-value", report)
        self.assertNotIn("private-unit-value", report)
        self.assertNotIn("INSERT INTO", report)
        return report

    def test_subtests_count_the_parent_once(self):
        import pytest

        if not hasattr(pytest, "SubtestReport"):
            self.skipTest("requires built-in pytest subtests")
        (self.root / "test_sub.py").write_text(
            """
import pytest

def test_pass(subtests):
    for i in range(3):
        with subtests.test(i=i):
            assert i >= 0

def test_skip(subtests):
    with subtests.test():
        pytest.skip("one case")

def test_fail(subtests):
    with subtests.test():
        assert False
""",
            encoding="utf-8",
        )
        (self.root / "conftest.py").write_text(
            """
import pytest

@pytest.hookimpl(tryfirst=True)
def pytest_runtest_logreport(report):
    report.duration = 100 if isinstance(report, pytest.SubtestReport) else 1
""",
            encoding="utf-8",
        )
        history = self.root / "history.json"
        reports = []
        for args in ([], ["-n2", "--dist=loadfile"]):
            with self.subTest(args=args):
                raw = self.execute(*args, "test_sub.py::test_pass", "test_sub.py::test_skip")
                reports.append(raw)
                data = json.loads(raw)
                self.assertTrue(data["successful"])
                self.assertEqual(data["ran"], 2)
                self.assertEqual(data["skipped"], ["test_sub.py::test_skip"])
                saved = history.read_bytes()
                group = json.loads(saved)["groups"]["test_sub.py"]
                self.assertEqual((group["tests"], group["ns"]), (2, 6_000_000_000))
                failed = self.execute(*args, "test_sub.py::test_fail", expected=1)
                self.assertFalse(json.loads(failed)["successful"])
                self.assertEqual(history.read_bytes(), saved)
        self.assertIn("2 matching tests", compare(*reports))

    def test_each_requires_one_execution_per_worker(self):
        (self.root / "test_each.py").write_text("def test_ok(): pass\n", encoding="utf-8")
        args = ("-n2", "--dist=each", "test_each.py")
        first = self.execute(*args)
        data = json.loads(first)
        self.assertTrue(data["successful"])
        self.assertEqual(data["tests"], ["test_each.py::test_ok"] * 2)
        self.assertEqual(data["ran"], 2)
        self.assertIn("2 matching tests", compare(first, self.execute(*args)))
        history = self.root / "history.json"
        saved = history.read_bytes()
        self.assertEqual(json.loads(saved)["groups"]["test_each.py"]["tests"], 2)
        (self.root / "conftest.py").write_text(
            """
import pytest

@pytest.hookimpl(tryfirst=True)
def pytest_runtest_protocol(item):
    if item.config.workerinput["workerid"] == "gw1":
        return True  # Suppress execution without failing the process.
""",
            encoding="utf-8",
        )
        missing = self.execute(*args)
        self.assertFalse(json.loads(missing)["successful"])
        with self.assertRaises(ValueError):
            compare(first, missing)
        self.assertEqual(history.read_bytes(), saved)

        (self.root / "conftest.py").unlink()
        (self.root / "test_each.py").write_text(
            "import os\ndef test_crash(worker_id):\n"
            "    if worker_id == 'gw1':\n        os._exit(3)\n",
            encoding="utf-8",
        )
        crashed = self.execute(*args, "--max-worker-restart=0", expected=1)
        self.assertFalse(json.loads(crashed)["successful"])
        self.assertEqual(history.read_bytes(), saved)

    def test_serial_parallel_and_failures(self):
        serial = self.execute()
        parallel = self.execute("-n2", "--dist=loadfile")
        for raw, workers in [(serial, 1), (parallel, 2)]:
            data = json.loads(raw)
            self.assertTrue(data["successful"])
            self.assertEqual(data["ran"], 6)
            self.assertEqual(len(data["workers"]), workers)
            self.assertEqual(data["skipped"], ["test_example.py::test_skipped"])
            self.assertEqual(data["expected_failures"], ["test_example.py::test_expected_failure"])
            self.assertIn("fixture test_example.py::row", render(raw, 20))
            self.assertIn("TestCase test_records.Records", render(raw, 20))
        self.assertIn("6 matching tests", compare(serial, parallel))
        file = self.root / "history.json"
        history = file.read_bytes()
        self.assertEqual(set(json.loads(history)["groups"]), {"test_example.py", "test_records.py"})
        (self.root / "test_bad.py").write_text(
            "def test_break():\n    assert False\n", encoding="utf-8"
        )
        bad = self.execute("-x", expected=1)
        self.assertFalse(json.loads(bad)["successful"])
        self.assertEqual(file.read_bytes(), history)
        with self.assertRaises(ValueError):
            compare(serial, bad)

    def test_final_session_status_controls_publication(self):
        (self.root / "conftest.py").write_text(
            """
from pathlib import Path
import pytest

@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session):
    if hasattr(session.config, "workerinput"):
        return
    mode = Path("finish").read_text()
    if mode == "fail":
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
    elif mode == "raise":
        raise RuntimeError("late finish error")
    elif mode == "interrupt":
        pytest.exit("late finish error", returncode=2)
""",
            encoding="utf-8",
        )
        history = self.root / "history.json"
        mode = self.root / "finish"
        for args in ([], ["-n2", "--dist=loadfile"]):
            with self.subTest(args=args):
                seed = History("pytest-loadfile").update([("old.py", 1, 50)])
                history.write_text(seed, encoding="utf-8")
                mode.write_text("clean")
                clean = self.execute(*args)
                self.assertTrue(json.loads(clean)["successful"])
                saved = history.read_bytes()
                self.assertEqual(json.loads(saved)["groups"]["old.py"]["age"], 1)
                mode.write_text("fail")
                failed = self.execute(*args, expected=1)
                self.assertFalse(json.loads(failed)["successful"])
                with self.assertRaises(ValueError):
                    compare(clean, failed)
                self.assertEqual(history.read_bytes(), saved)
                for failure, status in (("raise", 1), ("interrupt", 2)):
                    mode.write_text(failure)
                    self.execute(*args, expected=status, finish_error=True)
                    self.assertEqual(history.read_bytes(), saved)

    def run_groups(self, mode, costs, *args, size=1):
        for log in self.root.glob("gw*.log"):
            log.unlink()
        # Different parameter counts can otherwise reuse same-second bytecode.
        files = [f"test_group{i}_size{size}.py" for i in range(len(costs))]
        for i, file in enumerate(files):
            (self.root / file).write_text(
                "from pathlib import Path\n"
                "import pytest\n"
                "class TestNew:\n"
                f"    @pytest.mark.parametrize('case', range({size}))\n"
                "    def test_order(self, worker_id, case):\n"
                "        with Path(worker_id + '.log').open('a') as out:\n"
                f"            print({i},file=out)\n",
                encoding="utf-8",
            )
        keys = [name + ("::TestNew" if mode == "loadscope" else "") for name in files]
        seed = History("pytest-" + mode).update(
            [(key, size, cost) for key, cost in zip(keys, costs, strict=True)]
        )
        history = self.root / "history.json"
        history.write_text(seed, encoding="utf-8")
        report = json.loads(self.execute("-n2", "--dist=" + mode, *args, *files))
        self.assertTrue(report["successful"])
        self.assertEqual(report["ran"], len(files) * size)
        self.assertEqual(
            report["tests"],
            [f"{file}::TestNew::test_order[{i}]" for file in files for i in range(size)],
        )
        groups = json.loads(history.read_text())["groups"]
        self.assertEqual(set(groups), set(keys))
        self.assertTrue(all(item["age"] == 0 for item in groups.values()))
        # Worker names and which worker asks for a fifth unit first can vary.
        return sorted(
            [int(i) for i in log.read_text().splitlines()] for log in self.root.glob("gw*.log")
        )

    def test_warm_xdist_keeps_balanced_pairs_and_promotes_a_long_tail(self):
        import xdist

        if not xdist.__version__.startswith(("3.8.", "3.9.")):
            self.skipTest("requires a supported xdist scheduler")
        for mode in ("loadfile", "loadscope"):
            with self.subTest(mode=mode):
                balanced = self.run_groups(mode, [375, 200, 25, 200])
                self.assertEqual(balanced, [[0, 2], [1, 3]])
                unbalanced = self.run_groups(mode, [375, 200, 200, 25], size=2)
                self.assertEqual(unbalanced, [[0, 0, 3, 3], [1, 1, 2, 2]])
                costs = [10, 10, 10, 10, 40]
                workers = self.run_groups(mode, costs)
                self.assertEqual([w[:2] for w in workers], [[0, 2], [4, 1]])
                explicit = self.run_groups(mode, costs, "--no-loadscope-reorder")
                self.assertEqual([w[:2] for w in explicit], [[0, 2], [1, 3]])

    def test_untested_xdist_version_keeps_native_order_with_one_notice(self):
        (self.root / "conftest.py").write_text(
            'import xdist\ndef pytest_configure(config):\n    xdist.__version__ = "3.10.0"\n',
            encoding="utf-8",
        )
        workers = self.run_groups("loadscope", [10, 10, 10, 10, 40])
        self.assertEqual([w[:2] for w in workers], [[0, 2], [1, 3]])
        self.assertEqual(self.output.count("default order for pytest-xdist 3.10.0"), 1)
