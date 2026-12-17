"""Exercise the public runner through Django's CLI, including actual worker processes."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from djangocord._native import compare, render

WORKLOAD = Path(__file__).with_name("profile_app.py")
LABELS = ["profile_app." + name for name in ("Repeated", "Shared", "Plain", "Transactional")]


class ProfileTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def profile(self, *options, labels=LABELS, expected=0, shared=False, messages=()):
        report = self.root / "run" / "profile.json"
        report.unlink(missing_ok=True)
        env = dict(os.environ)
        env.pop("USE_SHARED", None)
        if shared:
            env["USE_SHARED"] = "1"
        p = subprocess.run(
            [
                sys.executable,
                str(WORKLOAD),
                "test",
                *labels,
                *options,
                "--cord-report",
                str(report),
            ],
            capture_output=True,
            text=True,
            env=env,
            timeout=90,
            cwd=self.root,
        )
        self.assertEqual(p.returncode, expected, p.stderr)
        self.assertIn("DjangoCord", p.stderr)
        for message in messages:
            self.assertIn(message, p.stderr)
        return report.read_text(encoding="utf-8")

    def test_completed_instances_are_collectible_before_suite_teardown(self):
        report = json.loads(self.profile(labels=["profile_app.Lifetime"]))
        self.assertEqual(report["ran"], 3)
        self.assertTrue(report["successful"])

    def test_setup_patch_is_restored_on_each_exit_path(self):
        report = self.profile(
            labels=["profile_app.Cleanup"],
            expected=1,
            messages=("AssertionError: setup failed", "RuntimeError: body error"),
        )
        self.assertEqual(json.loads(report)["skipped"], ["profile_app.Cleanup.test_skip"])

    def test_parallel_subtests_retain_their_assertion_failures(self):
        for case in ("PlainSubtest", "DjangoSubtest"):
            with self.subTest(case=case):
                report = self.profile(
                    "--parallel=2",
                    labels=["profile_app.Plain.test_ok", "profile_app." + case],
                    expected=1,
                    messages=("AssertionError: subtest assertion", "FAILED (failures=1)"),
                )
                self.assertFalse(json.loads(report)["successful"])

    def test_serial_parallel_and_reuse(self):
        serial = self.profile()
        parallel = self.profile("--parallel=2", "--reverse")
        after = self.profile("--parallel=2", shared=True)
        for raw in (serial, parallel, after):
            report = json.loads(raw)
            self.assertNotIn("do-not-print-fixture", raw)
            self.assertNotIn("INSERT INTO", raw)
            self.assertEqual(report["ran"], 9)
            self.assertTrue(report["successful"])
            self.assertEqual(report["skipped"], ["profile_app.Plain.test_skipped"])
            classes = [c["name"] for c in report["classes"] if c["repeated"]]
            self.assertEqual(classes, ["profile_app.Repeated"] if raw != after else [])
        self.assertIn("9 matching tests", compare(serial, parallel))
        self.assertIn("9 matching tests", compare(parallel, after))
        self.assertIn("profile_app.Repeated", render(serial, 10))
        self.assertNotIn("profile_app.Transactional", render(parallel, 10))
        previous = json.loads(parallel)["totals"]
        improved = json.loads(after)["totals"]
        self.assertEqual(previous["writes"] - improved["writes"], 2)
        self.assertLess(improved["queries"], previous["queries"])

    def test_django_phases_and_older_profiles(self):
        raw = self.profile("--cord-migrate")
        data = json.loads(raw)
        phases = data.pop("phase_ns")
        self.assertEqual(
            set(phases),
            {"runner", "discovery", "database_setup", "checks", "suite", "database_teardown"},
        )
        self.assertEqual(phases["suite"], data["elapsed_ns"])
        self.assertTrue(all(n > 0 for n in phases.values()))
        self.assertGreaterEqual(
            phases["runner"], sum(n for key, n in phases.items() if key != "runner")
        )
        plan = data.pop("database_migrations")
        self.assertEqual(plan["backend"], "rust")
        self.assertEqual(plan["created_models"], 0)
        self.assertIn("no model operations accelerated", render(raw, 10))
        old = json.dumps(data)
        self.assertIn("database setup", compare(raw, raw))
        self.assertIn("database teardown", render(raw, 10))
        self.assertNotIn("database setup", compare(old, raw))
        self.assertNotIn("database setup", render(old, 10))
        plan.update(forward_creates=1, created_models=17, forward_operations=28, forward_joins=2)
        data["database_migrations"] = plan
        self.assertIn("batched models 17 | create batches 1", render(json.dumps(data), 10))

    def test_failures_and_incomplete_suites_do_not_compare(self):
        good = self.profile(labels=["profile_app.Plain"])
        bad = self.profile(
            "--parallel=2", labels=["profile_app.Broken", "profile_app.Plain"], expected=1
        )
        self.assertFalse(json.loads(bad)["successful"])
        for other in (bad, "{}", "not a report"):
            with self.assertRaises(ValueError):
                compare(good, other)
        for updates in (
            {"ran": 1},
            {"tests": ["same", "same"]},
            {"skipped": []},
            {"expected_failures": ["a"]},
            {"schema": 0},
            {"ran": 0, "tests": []},
        ):
            with self.assertRaises(ValueError):
                compare(good, json.dumps(dict(json.loads(good), **updates)))

    def test_conflicting_factory_names_rejected(self):
        from djangocord.test import FastTestCase

        for name in ["setUp", "test_first", "client", "_private", "id", "__init__"]:
            with self.subTest(name=name), self.assertRaises(TypeError):
                type("Invalid", (FastTestCase,), {"shared_data": {name: lambda cls: None}})
