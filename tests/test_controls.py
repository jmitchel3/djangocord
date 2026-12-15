"""SQLite workloads where acceleration should do no more work than Django."""

import unittest
from contextlib import contextmanager, nullcontext
from unittest.mock import patch

from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.state import ModelState
from django.test.utils import override_settings
from test_migrations import add, fast, m, move, pk, shape, trial

CONTRIB = ("contenttypes", "auth", "admin", "sessions")


@contextmanager
def control(name, count=40):
    """Yield an applied history and both endpoints for tests and benchmarks."""
    if name == "contrib":
        apps = ["django.contrib." + label for label in CONTRIB]
        with override_settings(INSTALLED_APPS=apps), trial() as db:
            # Use a real loader, including Django's built-in migration files.
            ex = MigrationExecutor(db.connection)
            latest = ex.loader.graph.leaf_nodes()
            move(ex, latest)
            yield (
                ex,
                [(label, None) for label in ("admin", "auth", "contenttypes", "sessions")],
                latest,
            )
        return
    if name != "callbacks":
        raise ValueError(name)

    with trial() as ex:
        reads = []

        def read(apps, editor):
            objects = apps.get_model("notes", "Book").objects.using(editor.connection.alias)
            reads.append(tuple(objects.values_list("id", flat=True)))

        base = ("notes", "base")
        models = [m.CreateModel("Book", [pk()])]
        models.extend(m.CreateModel(f"Other{i}", [pk()]) for i in range(1, count))
        add(ex, *base, models)
        parent = base
        for i in range(10):
            key = ("notes", f"read{i}")
            add(ex, *key, [m.RunPython(read, read)], parent)
            parent = key
        move(ex, [parent])
        with ex.connection.cursor() as cursor:
            cursor.execute("INSERT INTO notes_book (id) VALUES (7)")
        reads.clear()
        yield ex, [base], [parent]
        assert reads == [(7,)] * 20


def trace(name, backend):
    with control(name) as (ex, base, latest):
        renders, ddl, events = [], [], []
        original = ModelState.render
        before = shape(ex)

        def render(model, apps):
            renders.append(model.name)
            return original(model, apps)

        def capture(execute, statement, params, many, context):
            if statement.split()[0] in ("CREATE", "DROP", "ALTER"):
                ddl.append((statement, params))
            return execute(statement, params, many, context)

        ex.progress_callback = lambda name, *args: events.append((name, *map(str, args)))
        with (
            patch.object(ModelState, "render", render),
            ex.connection.execute_wrapper(capture),
            fast.accelerated(backend=backend, profile=True) if backend else nullcontext() as stats,
        ):
            move(ex, base)
            middle = shape(ex)
            move(ex, latest)
        assert before == shape(ex)
        return (middle, before, ddl, events, len(renders)), stats


class ControlTests(unittest.TestCase):
    def test_controls_match_django_including_render_counts(self):
        for name, reason in (("callbacks", "data_only"), ("contrib", "snapshot_cost")):
            expected, _ = trace(name, None)
            if name == "callbacks":
                self.assertEqual(expected[-1], 80)
            else:
                self.assertGreater(len(expected[2]), 0)
                self.assertEqual(expected[0][1], [])
            for backend in ("python", "rust"):
                with self.subTest(name=name, backend=backend):
                    actual, stats = trace(name, backend)
                    self.assertEqual(actual, expected)
                    self.assertEqual(stats.renders, expected[-1])
                    self.assertEqual(stats.fallback_reasons, {reason: 1})
                    self.assertEqual((stats.plans, stats.fallbacks, stats.snapshots), (0, 1, 0))
                    if name == "callbacks":
                        self.assertEqual(
                            stats.phase_renders, {"prepare": 40, "reverse": 0, "forward": 40}
                        )

    def test_sql_and_separate_state_operations(self):
        for wrapper in (m.RunSQL, m.SeparateDatabaseAndState):
            for state_change in (False, True):
                with self.subTest(wrapper=wrapper, state_change=state_change), trial() as ex:
                    ops = [m.CreateModel("View", [pk()])] if state_change else []
                    args = ("SELECT 1", "SELECT 1") if wrapper is m.RunSQL else ()
                    add(ex, "notes", "one", [wrapper(*args, state_operations=ops)])
                    move(ex, [("notes", "one")])
                    with fast.accelerated() as stats:
                        move(ex, [("notes", None)])
                    self.assertEqual(
                        stats.fallback_reasons, {} if state_change else {"data_only": 1}
                    )
                    self.assertEqual(stats.plans, int(state_change))
