"""Diagnostics must leave normal execution, other scopes and Django hooks alone."""

import os
import unittest
from unittest.mock import patch

from django.db.migrations.state import ModelState
from test_leaves import fixture
from test_migrations import add, f, fast, m, move, pk, shape, trial

BASE = [("notes", "base")]
LATEST = [("notes", "children")]


class StatsTests(unittest.TestCase):
    def tearDown(self):
        fast.uninstall()

    def test_profiling_is_optional_and_scoped(self):
        original = ModelState.render
        with trial() as ex:
            fixture(ex, 3)
            move(ex, LATEST)
            with fast.accelerated() as ordinary:
                self.assertIs(ModelState.render, original)
                with fast.accelerated(profile=True) as stats:
                    self.assertIsNot(ModelState.render, original)
                    move(ex, BASE)
                    move(ex, LATEST)
                    first = stats.renders
                    self.assertGreater(first, 0)
                    with fast.accelerated(backend="python") as inner:
                        move(ex, BASE)
                        move(ex, LATEST)
                    self.assertEqual(inner.renders, 0)
                    self.assertEqual(first, stats.renders)
                self.assertIs(ModelState.render, original)
                move(ex, BASE)
                move(ex, LATEST)
            self.assertEqual(ordinary.renders, 0)
            self.assertFalse(any(ordinary.phase_seconds.values()))
            self.assertEqual(stats.renders, first)
            self.assertEqual(
                stats.eligible, {"projected_snapshots": 1, "leaf_reversals": 1, "leaf_restores": 1}
            )
            self.assertEqual((stats.snapshots, stats.full_snapshots), (1, 0))

    def test_exclusive_phase_times_include_delegated_work(self):
        with trial() as ex:
            add(ex, "notes", "base", [m.CreateModel("Book", [pk()])])
            add(ex, "notes", "children", [m.RunPython(m.RunPython.noop, m.RunPython.noop)], BASE[0])
            move(ex, LATEST)
            with (
                fast.accelerated(profile=True) as stats,
                patch("djangocord.migrate._stats.perf_counter", side_effect=[1, 2, 4, 8, 10, 15]),
            ):
                move(ex, BASE)
                move(ex, LATEST)
            self.assertEqual(stats.phase_seconds, {"prepare": 5, "reverse": 2, "forward": 5})
            self.assertEqual(stats.phase_renders, {"prepare": 1, "reverse": 0, "forward": 1})
            self.assertEqual(stats.fallback_reasons, {"data_only": 1})

    def test_profiling_install_and_disabled_lifetimes(self):
        original = ModelState.render
        with patch.dict(os.environ, DJANGO_FAST_MIGRATE_DISABLE="1"):
            self.assertEqual(fast.install(profile=True).backend, "disabled")
            self.assertIs(ModelState.render, original)
        with self.assertRaises(TypeError):
            fast.install(profile="yes")
        self.assertFalse(fast.installed())
        stats = fast.install(profile=True)
        self.assertIs(stats, fast.install(profile=True))
        with self.assertRaises(RuntimeError):
            fast.install(profile=False)
        with trial() as ex:
            fixture(ex, 2)
            move(ex, LATEST)
            self.assertGreater(stats.phase_renders["forward"], 0)
            with fast.accelerated(profile=True) as inner:
                fast.uninstall()
                move(ex, BASE)
                self.assertGreater(inner.renders, 0)
                self.assertEqual(stats.phase_renders["reverse"], 0)
        self.assertIs(ModelState.render, original)

    def test_failure_records_candidate_once_and_restores_hooks(self):
        original = ModelState.render
        with trial() as ex:
            fixture(ex, 3)
            move(ex, LATEST)

            def reject(execute, sql, params, many, context):
                if sql.startswith("DROP TABLE"):
                    raise RuntimeError("test error")
                return execute(sql, params, many, context)

            with (
                self.assertRaisesRegex(RuntimeError, "test error"),
                fast.accelerated(profile=True) as stats,
                ex.connection.execute_wrapper(reject),
            ):
                move(ex, BASE)
            self.assertEqual(stats.eligible["leaf_reversals"], 1)
            self.assertEqual(stats.leaf_reversals, 0)
            self.assertGreater(stats.phase_renders["reverse"], 0)
            self.assertIs(ModelState.render, original)

    def test_failing_final_callback_does_not_authorize_a_restore(self):
        def fail(event, *args):
            if event == "unapply_success":
                raise RuntimeError("after recording rollback")

        for backend in ("python", "rust"):
            with self.subTest(backend=backend), trial() as ex:
                fixture(ex, 3)
                move(ex, LATEST)
                before = shape(ex)
                with fast.accelerated(backend=backend, profile=True) as stats:
                    ex.progress_callback = fail
                    with self.assertRaisesRegex(RuntimeError, "after recording rollback"):
                        move(ex, BASE)
                    self.assertEqual(shape(ex)[1], BASE)
                    ex.progress_callback = None
                    move(ex, LATEST)
                self.assertEqual(shape(ex), before)
                self.assertEqual(stats.eligible, {"projected_snapshots": 1, "leaf_reversals": 1})
                self.assertEqual((stats.leaf_reversals, stats.leaf_restores), (0, 0))

    def test_reason_counts_are_per_scope_and_cumulative(self):
        with trial() as ex:
            add(ex, "notes", "base", [m.CreateModel("Book", [pk()])])
            add(
                ex,
                "notes",
                "children",
                [m.AddField("book", "x", f.IntegerField(null=True))],
                BASE[0],
            )
            move(ex, LATEST)
            with fast.accelerated() as stats:
                for _ in range(2):
                    for target in (BASE, LATEST):
                        ex.loader.applied_migrations = ex.recorder.applied_migrations()
                        ex.migrate(target, fake=True)
                move(ex, BASE)
            self.assertEqual(stats.fallback_reasons, {"fake": 2})
            self.assertEqual((stats.fallbacks, stats.plans, stats.full_snapshots), (2, 1, 1))
            self.assertEqual(fast.Stats("rust").fallback_reasons, {})
