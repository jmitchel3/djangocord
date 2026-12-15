"""Checks for a bounded, advisory scheduling cache, independent of test order."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from djangocord._artifacts import load_history, save_history
from djangocord._native import History
from djangocord.test import FastRunner

WORKLOAD = Path(__file__).with_name("profile_app.py")


class HistoryTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.file = self.root / "history.json"

    def test_stale_input_and_smallest_queues(self):
        history = History("django")
        data = history.update([("Old", 4, 10), ("New", 1, 100)])
        with self.assertRaises(ValueError):
            History("pytest", data)
        for raw in ("bad", "[]", '{"schema":42}', data.replace('"ns":10', '"ns":0')):
            self.file.write_text(raw, encoding="utf-8")
            with self.assertWarns(RuntimeWarning):
                self.assertIsNone(load_history(self.file, "django"))
            self.assertEqual(self.file.read_text(encoding="utf-8"), raw)
        self.assertEqual(history.plan([], 2)[0], [])
        self.assertEqual(history.plan([("x", 3, 0)], 9)[0], [0])

    def test_preserves_suite_boundaries_and_explicit_order(self):
        from django.test import SimpleTestCase, TestCase

        groups = []
        observed = []
        for idx in range(6):
            cls = type("A" + str(idx), (TestCase if idx < 5 else SimpleTestCase,), {})
            groups.append(unittest.TestSuite([cls()]))
            observed.append(
                (f"{cls.__module__}.{cls.__qualname__}", 1, [10, 10, 10, 10, 40, 1][idx])
            )
        save_history(self.file, History("django"), observed)
        for options, expected in [
            ({}, [4, 0, 1, 2, 3, 5]),
            ({"shuffle": 19}, list(range(6))),
            ({"reverse": True}, list(range(6))),
            ({"no_cord_history": True}, list(range(6))),
        ]:
            with self.subTest(opts=options):
                runner = FastRunner(cord_history=self.file, verbosity=0, **options)
                suite = runner.parallel_test_suite(groups.copy(), 2)
                runner._schedule(suite)
                self.assertEqual(
                    [id(g) for g in suite.subsuites], [id(groups[i]) for i in expected]
                )
        with self.assertRaisesRegex(ValueError, "different files"):
            FastRunner(cord_history=self.file, cord_report=self.file)

    def test_parallel_history_and_failing_suite(self):
        def run(*extra):
            return subprocess.run(
                [
                    sys.executable,
                    str(WORKLOAD),
                    "test",
                    "profile_app.Repeated",
                    "profile_app.Shared",
                    "profile_app.Plain",
                    *extra,
                    "--parallel=2",
                    "--testrunner=djangocord.test.FastRunner",
                    "--cord-migrate",
                ],
                capture_output=True,
                text=True,
                cwd=self.root,
                timeout=90,
            )

        result = run()
        self.assertEqual(result.returncode, 0, result.stderr)
        file = self.root / ".djangocord/django-history.json"
        previous = file.read_bytes()
        history = json.loads(previous)
        self.assertEqual(
            set(history["groups"]),
            {"profile_app." + name for name in ("Repeated", "Shared", "Plain")},
        )
        self.assertEqual(sum(g["tests"] for g in history["groups"].values()), 7)
        self.assertTrue(all(g["ns"] > 0 for g in history["groups"].values()))
        failed = run("profile_app.Broken", "--failfast")
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("deliberate fixture failure", failed.stderr)
        self.assertEqual(file.read_bytes(), previous)
