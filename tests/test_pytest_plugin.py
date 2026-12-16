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
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        if finish_error:
            self.assertIn("late finish error", result.stderr)
            self.assertFalse(out.exists())
            return
        report = out.read_text(encoding="utf-8")
        self.assertNotIn("private-orm-value", report)
        self.assertNotIn("private-unit-value", report)
        self.assertNotIn("INSERT INTO", report)
        return report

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

    def test_warm_xdist_schedules_the_long_group_first_and_respects_explicit_order(self):
        files = [f"test_group{i}.py" for i in range(5)]
        for i, file in enumerate(files):
            (self.root / file).write_text(
                "from pathlib import Path\n"
                "class TestNew:\n"
                "    def test_order(self, worker_id):\n"
                "        with Path(worker_id + '.log').open('a') as out:\n"
                f"            print({i},file=out)\n",
                encoding="utf-8",
            )
        for mode, ordered in (("loadfile", True), ("loadscope", True), ("loadscope", False)):
            with self.subTest(mode=mode, ordered=ordered):
                for f in self.root.glob("gw*.log"):
                    f.unlink()
                keys = [name + ("::TestNew" if mode == "loadscope" else "") for name in files]
                seed = History("pytest-" + mode).update(
                    [(key, 1, 40 if i == 4 else 10) for i, key in enumerate(keys)]
                )
                history = self.root / "history.json"
                history.write_text(seed, encoding="utf-8")
                args = [] if ordered else ["--no-loadscope-reorder"]
                report = json.loads(self.execute("-n2", "--dist=" + mode, *args, *files))
                self.assertTrue(report["successful"])
                self.assertEqual(report["ran"], 5)
                workers = [w.read_text().splitlines() for w in self.root.glob("gw*.log")]
                self.assertEqual(sorted(row for worker in workers for row in worker), list("01234"))
                self.assertEqual("4" in [w[0] for w in workers], ordered)
                groups = json.loads(history.read_text())["groups"]
                self.assertEqual(set(groups), set(keys))
                self.assertTrue(all(item["age"] == 0 for item in groups.values()))
