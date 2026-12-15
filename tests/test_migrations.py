"""Standalone SQLite parity tests. Each trial owns its in-memory database."""

import os
import random
import unittest
from contextlib import contextmanager, nullcontext
from unittest.mock import patch

import django
from django.conf import settings
from django.db import connections
from django.db import migrations as m
from django.db import models as f
from django.db.migrations.exceptions import InvalidBasesError
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.graph import MigrationGraph
from django.db.migrations.state import ModelState, ProjectState

import djangocord.migrate as fast
from djangocord._native import Planner
from djangocord.migrate._planner import PythonPlanner

if not settings.configured:
    settings.configure(
        INSTALLED_APPS=[],
        SECRET_KEY="in-memory-only",
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        DEFAULT_AUTO_FIELD="django.db.models.AutoField",
    )
django.setup()


def pk():
    return ("id", f.AutoField(primary_key=True))


@contextmanager
def trial():
    db = connections["default"]
    if db.vendor != "sqlite" or db.settings_dict["NAME"] != ":memory:":
        raise RuntimeError("The standalone test suite requires a new in-memory database")
    try:
        executor = MigrationExecutor(db)
        executor.loader.graph = MigrationGraph()
        yield executor
    finally:
        if db.connection is not None:
            db.connection.close()
        del connections["default"]


def add(executor, app, name, operations, parent=None):
    migration = m.Migration(name, app)
    migration.operations = operations
    graph = executor.loader.graph
    graph.add_node((app, name), migration)
    if parent:
        graph.add_dependency(migration, (app, name), parent)
    return migration


def move(executor, targets):
    executor.loader.applied_migrations = executor.recorder.applied_migrations()
    return executor.migrate(targets)


def shape(executor):
    db = executor.connection
    with db.cursor() as cursor:
        cursor.execute(
            "SELECT name, sql FROM sqlite_master WHERE type IN ('table','index') ORDER BY name"
        )
        return cursor.fetchall(), sorted(executor.recorder.applied_migrations())


def round_trip(backend=None):
    with trial() as ex:
        events = []
        readers = []

        def read(apps, schema_editor):
            writer = apps.get_model("press", "Writer")
            book = apps.get_model("library", "Book")
            target = book._meta.get_field("writer").remote_field.model
            readers.append((target is writer, hasattr(target, "pen_name")))

        add(ex, "press", "001", [m.CreateModel("Writer", [pk()])])
        add(
            ex,
            "library",
            "001",
            [
                m.CreateModel(
                    "Book",
                    [
                        pk(),
                        ("writer", f.ForeignKey("press.Writer", f.CASCADE, related_name="books")),
                        ("editors", f.ManyToManyField("press.Writer", related_name="+")),
                    ],
                )
            ],
            ("press", "001"),
        )
        add(
            ex,
            "library",
            "002",
            [
                m.RunPython(read, read),
                m.AddField("book", "title", f.TextField(null=True)),
                m.AddIndex("book", f.Index(fields=["title"], name="title_idx")),
            ],
            ("library", "001"),
        )
        add(
            ex,
            "press",
            "002",
            [m.AddField("writer", "pen_name", f.TextField(null=True)), m.RunPython(read, read)],
            ("library", "002"),
        )

        def progress(status, *args):
            if status in ("unapply_success", "apply_success"):
                events.append((status, args[0].app_label, args[0].name))

        ex.progress_callback = progress
        latest = ex.loader.graph.leaf_nodes()
        move(ex, latest)
        before = shape(ex)
        sql = []

        def capture(execute, statement, params, many, context):
            if statement.split(" ", 1)[0].upper() in ("CREATE", "DROP", "ALTER"):
                sql.append(statement)
            return execute(statement, params, many, context)

        with ex.connection.execute_wrapper(capture):
            with fast.accelerated(backend=backend) if backend else nullcontext() as stats:
                move(ex, [("press", None)])
                middle = shape(ex)
                move(ex, latest)
        return (before, middle, shape(ex), events, readers, sql), stats


class PlannerTests(unittest.TestCase):
    def test_randomized_graph_edits(self):
        rng = random.Random(728)
        keys = [("app" + str(i % 4), str(i)) for i in range(45)]
        rows = [(k, rng.sample(keys, 2)) for k in keys]
        python, rust = PythonPlanner(rows), Planner(rows)
        for index in range(1000):
            key = rng.choice(keys)
            if index % 8 == 0:
                python.remove(key)
                rust.remove(key)
            else:
                refs = rng.choices(keys, k=index % 5)
                delay = index % 3 == 0
                self.assertEqual(rust.update(key, refs, delay), python.update(key, refs, delay))
            self.assertEqual(rust.dependencies([key]), python.dependencies([key]))


class MigrationTests(unittest.TestCase):
    def tearDown(self):
        fast.uninstall()

    def test_stock_python_rust(self):
        expected, _ = round_trip()
        self.assertEqual(expected[0], expected[2])
        self.assertEqual(expected[1][1], [])
        self.assertEqual(len(expected[3]), 12)
        self.assertEqual(
            expected[4],
            [(True, False), (True, True), (True, True), (True, False), (True, False), (True, True)],
        )
        self.assertGreater(len(expected[5]), 4)
        for backend in ("python", "rust"):
            actual, stats = round_trip(backend)
            self.assertEqual(expected, actual)
            self.assertEqual(stats.plans, 1)
            self.assertEqual(stats.fallbacks, 0)
            self.assertEqual(stats.snapshots, 4)
            self.assertGreater(stats.reloads, 0)

    def test_clone_does_not_retarget_original_fields(self):
        state = ProjectState()
        state.add_model(ModelState("shop", "Maker", [pk()]))
        state.add_model(
            ModelState("shop", "Item", [pk(), ("maker", f.ForeignKey("shop.Maker", f.CASCADE))])
        )
        with fast.accelerated():
            original = state.apps.get_model("shop", "Maker")
            item = state.apps.get_model("shop", "Item")
            later = state.clone()
            later.add_field("shop", "maker", "code", f.TextField(), True)
            self.assertIs(item._meta.get_field("maker").remote_field.model, original)
            self.assertFalse(hasattr(original, "code"))
            self.assertTrue(hasattr(later.apps.get_model("shop", "Maker"), "code"))

    def test_invalid_intermediate_history_fails_before_any_ddl(self):
        for retained in (True, False):
            for missing in (True, False):
                for backend in (None, "rust", "python"):
                    with (
                        self.subTest(retained=retained, missing=missing, backend=backend),
                        trial() as ex,
                    ):
                        add(ex, "aaa", "001", [m.CreateModel("Start", [pk()])])
                        mid = add(ex, "bbb", "001", [])
                        add(ex, "ccc", "001", [m.CreateModel("End", [pk()])])
                        move(ex, ex.loader.graph.leaf_nodes())
                        before = shape(ex)
                        bad = [
                            m.CreateModel("Child", [("code", f.TextField())], bases=("bbb.parent",))
                        ]
                        if not missing:
                            bad.append(m.CreateModel("Parent", [pk()]))
                        mid.operations = [m.SeparateDatabaseAndState(state_operations=bad)]
                        calls = []
                        ex.progress_callback = lambda status, *args, log=calls: log.append(status)
                        targets = [("ccc", None), ("aaa", None)]
                        if not retained:
                            targets.append(("bbb", None))
                        with (
                            fast.accelerated(backend=backend) if backend else nullcontext() as stats
                        ):
                            with self.assertRaises(InvalidBasesError):
                                move(ex, targets)
                        self.assertEqual(calls, ["render_start"])
                        self.assertEqual(shape(ex), before)
                        if stats:
                            self.assertEqual(stats.fallbacks, 1)

    def test_reverse_failure_is_not_retried(self):
        calls = []

        def fail(*args):
            calls.append(True)
            raise RuntimeError("deliberate rollback error")

        with trial() as ex:
            add(
                ex,
                "app",
                "001",
                [m.CreateModel("Start", [pk()]), m.RunPython(m.RunPython.noop, fail)],
            )
            move(ex, [("app", "001")])
            before = shape(ex)
            with self.assertRaisesRegex(RuntimeError, "deliberate"):
                with fast.accelerated() as stats:
                    move(ex, [("app", None)])
            self.assertEqual(stats.plans, 1)
            self.assertEqual(calls, [True])
            self.assertEqual(shape(ex), before)
            self.assertFalse(fast.installed())

    def test_nested_and_explicit_lifetimes(self):
        original = MigrationExecutor._migrate_all_backwards
        with fast.accelerated():
            with fast.accelerated(backend="python"):
                self.assertTrue(fast.installed())
            self.assertTrue(fast.installed())
        self.assertIs(original, MigrationExecutor._migrate_all_backwards)
        stats = fast.install()
        self.assertIs(stats, fast.install())
        with fast.accelerated():
            fast.uninstall()
            self.assertTrue(fast.installed())
        self.assertFalse(fast.installed())
        self.assertIs(original, MigrationExecutor._migrate_all_backwards)

    def test_disabled(self):
        original = MigrationExecutor._migrate_all_backwards
        with patch.dict(os.environ, DJANGO_FAST_MIGRATE_DISABLE="1"), fast.accelerated() as stats:
            self.assertFalse(fast.installed())
            self.assertEqual(stats.backend, "disabled")
            self.assertIs(original, MigrationExecutor._migrate_all_backwards)

    def test_unknown_backend_is_rejected(self):
        with self.assertRaises(ValueError):
            fast.install(backend="other")
        self.assertFalse(fast.installed())
