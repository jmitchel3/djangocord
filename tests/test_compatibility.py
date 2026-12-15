"""Round trips for supported history, using only generated models and test data."""

import os
import unittest
from contextlib import contextmanager, nullcontext
from unittest.mock import patch
from uuid import uuid4

from django.core.exceptions import FieldDoesNotExist
from django.db import connections
from django.db import migrations as m
from django.db import models as f
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.graph import MigrationGraph
from django.db.migrations.state import ProjectState
from test_migrations import add, move, pk, shape, trial

import djangocord.migrate as fast
from djangocord._native import Planner
from djangocord.migrate._eligibility import _supported
from djangocord.migrate._planner import PythonPlanner, ScratchState, edges


class HistoryMixin:
    def label(self):
        return self.title.upper()


class Unsupported(m.RunPython):
    pass


def state_signature(state, check_registry=False):
    rows = []
    for key, model in sorted(state.models.items()):
        cls = state.apps.get_model(*key)
        fields = []
        for name, field in model.fields.items():
            rendered = cls._meta.get_field(name)
            remote = rendered.remote_field
            target = remote.model if remote else None
            if target and check_registry:
                assert target is state.apps.get_model(target._meta.label)
            fields.append((name, field.deconstruct(), target._meta.label if target else None))
        rows.append((key, fields, model.bases, tuple(cls._meta.managers_map)))
    return rows


def round_trip(database, backend, *, extensions=()):
    with database() as ex:
        events = []
        snapshots = []
        registries = []

        def read(apps, editor):
            entry = apps.get_model("notes", "Entry")
            author = apps.get_model("notes", "Author")
            assert entry._meta.get_field("owner").remote_field.model is author
            events.append(("read", entry(title="test").label(), tuple(entry._meta.managers_map)))

        add(ex, "notes", "base", [m.CreateModel("Writer", [pk()])])
        steps = [
            [
                m.CreateModel(
                    "Entry",
                    [
                        pk(),
                        ("name", f.TextField()),
                        ("writer", f.ForeignKey("notes.Writer", f.CASCADE)),
                        ("editors", f.ManyToManyField("notes.Writer", related_name="+")),
                    ],
                    bases=(HistoryMixin, f.Model),
                )
            ],
            [m.RenameField("entry", "name", "title")],
            [m.RenameField("entry", "writer", "owner")],
            [m.RenameModel("Writer", "Author")],
            [m.AlterModelManagers("Entry", [("entries", f.Manager())])],
            [m.RunPython(read, read), *extensions],
            [m.CreateModel("Writer", [pk(), ("new", f.TextField())])],
            [m.AddField("author", "pen_name", f.TextField(null=True))],
            [m.RenameField("author", "pen_name", "pseudonym")],
        ]
        parent = ("notes", "base")
        for i, ops in enumerate(steps):
            add(ex, "notes", str(i), ops, parent)
            parent = ("notes", str(i))
        ex.progress_callback = lambda name, *args: events.append(
            (name, args[0].name if args else None)
        )
        original = ex.unapply_migration

        def capture(state, migration, fake=False):
            snapshots.append((migration.name, state_signature(state, backend is not None)))
            registries.append(state.apps)
            return original(state, migration, fake)

        with fast.accelerated(backend=backend) if backend else nullcontext() as stats:
            first = move(ex, [parent])
            before = database_shape(ex)
            with patch.object(ex, "unapply_migration", capture):
                remaining = move(ex, [("notes", "base")])
            middle = database_shape(ex)
            after = move(ex, [parent])
            assert before == database_shape(ex)
            assert first.models == after.models
            if stats:
                assert (stats.plans, stats.snapshots, stats.fallbacks) == (1, 9, 0)
                assert stats.reloads > 0 and stats.models_selected >= stats.reloads
                assert len({id(apps) for apps in registries}) == 9
                # The old name was reused. Earlier foreign keys must still point
                # into their own registry, never to the new, unrelated Writer.
                for apps in registries:
                    if "entry" in apps.all_models["notes"]:
                        entry = apps.get_model("notes", "Entry")
                        for field in (*entry._meta.local_fields, *entry._meta.local_many_to_many):
                            if field.is_relation:
                                target = field.remote_field.model
                                assert target is apps.get_model(target._meta.label)
                                assert not hasattr(target, "new")
        return snapshots, remaining.models, events, before, middle


def database_shape(ex):
    if ex.connection.vendor == "sqlite":
        return shape(ex)
    with ex.connection.cursor() as cursor:
        cursor.execute("""
            SELECT table_name, column_name, data_type, is_nullable FROM information_schema.columns
              WHERE table_schema = 'public' AND table_name LIKE 'notes_%'
            UNION ALL
            SELECT tablename, indexname, indexdef, '' FROM pg_indexes
              WHERE schemaname = 'public' AND tablename LIKE 'notes_%'
            UNION ALL
            SELECT relname, conname, pg_get_constraintdef(c.oid), ''
              FROM pg_constraint c JOIN pg_class ON conrelid=pg_class.oid
              WHERE relname LIKE 'notes_%'
            UNION ALL
            SELECT extname, extversion, '', '' FROM pg_extension
            ORDER BY 1,2,3,4
        """)
        return cursor.fetchall(), sorted(ex.recorder.applied_migrations())


class CompatibilityTests(unittest.TestCase):
    def test_renamed_through_model_and_reused_name(self):
        for planner in (PythonPlanner, Planner):
            with self.subTest(planner=planner):
                state = ProjectState()
                for operation in [
                    m.CreateModel("Tag", [pk()]),
                    m.CreateModel("Story", [pk()]),
                    m.CreateModel(
                        "Link",
                        [
                            pk(),
                            ("tag", f.ForeignKey("news.Tag", f.CASCADE)),
                            ("story", f.ForeignKey("news.Story", f.CASCADE)),
                        ],
                    ),
                    m.AddField("story", "tags", f.ManyToManyField("news.Tag", through="news.Link")),
                ]:
                    operation.state_forwards("news", state)
                graph = planner([(key, edges(model)) for key, model in state.models.items()])
                scratch = ScratchState(state, graph, fast.Stats("test"))
                scratch.rename_model("news", "Link", "Tagging")
                story = scratch.apps.get_model("news", "Story")
                self.assertIs(
                    story._meta.get_field("tags").remote_field.through,
                    scratch.apps.get_model("news", "Tagging"),
                )
                key = ("news", "tagging")
                self.assertIn(("news", "story"), graph.update(key, edges(scratch.models[key])))
                self.assertEqual(graph.update(("news", "link"), []), [("news", "link")])

    def test_renames_managers_and_mixins(self):
        expected = round_trip(trial, None)
        self.assertEqual([name for name, _ in expected[0]], list("876543210"))
        for backend in ("python", "rust"):
            with self.subTest(backend=backend):
                self.assertEqual(round_trip(trial, backend), expected)

    def test_only_rendered_interval_needs_operation_support(self):
        # An unsupported operation outside the rendered pass must still run
        # through Django when applied, without disabling an independent plan.
        for where in ("prefix", "future", "inside"):
            with self.subTest(where=where), trial() as ex:
                op = Unsupported(m.RunPython.noop, m.RunPython.noop)
                base = [m.CreateModel("Item", [pk()])]
                step = [m.AddField("item", "name", f.TextField(null=True))]
                if where == "prefix":
                    base.append(op)
                if where == "inside":
                    step.append(op)
                add(ex, "store", "base", base)
                add(ex, "store", "step", step, ("store", "base"))
                add(ex, "store", "next", [op], ("store", "step"))
                move(ex, [("store", "step")])
                with fast.accelerated() as stats:
                    move(ex, [("store", "base")])
                self.assertEqual(stats.fallbacks, int(where == "inside"))
                self.assertEqual(
                    stats.fallback_reasons,
                    {"unsupported_operation": 1} if where == "inside" else {},
                )
                self.assertEqual(stats.reloads, int(where != "inside"))

    def test_prefix_cannot_hide_unsupported_models(self):
        with trial() as ex:
            add(
                ex,
                "items",
                "base",
                [
                    m.CreateModel("Item", [pk()]),
                    m.CreateModel("View", [], bases=("items.item",), options={"proxy": True}),
                ],
            )
            add(
                ex,
                "items",
                "step",
                [m.AddField("item", "name", f.TextField(null=True))],
                ("items", "base"),
            )
            move(ex, [("items", "step")])
            with fast.accelerated() as stats:
                move(ex, [("items", "base")])
            self.assertEqual((stats.plans, stats.fallbacks, stats.reloads), (0, 1, 0))
            self.assertEqual(stats.fallback_reasons, {"unsupported_model": 1})

    def test_unapplied_migration_between_two_targets_is_skipped(self):
        with trial() as ex:
            add(ex, "a", "one", [m.CreateModel("A", [pk()])])
            add(ex, "b", "one", [Unsupported(m.RunPython.noop, m.RunPython.noop)])
            add(ex, "c", "one", [m.CreateModel("C", [pk()])])
            move(ex, [("a", "one"), ("c", "one")])
            with fast.accelerated() as stats:
                move(ex, [("a", None), ("c", None)])
            self.assertEqual((stats.plans, stats.fallbacks, stats.snapshots), (1, 0, 2))


@contextmanager
def postgres_trial():
    """Never run migrations on the administrative connection."""
    import psycopg
    from psycopg import sql

    name = "test_dfm_" + uuid4().hex
    with psycopg.connect(dbname="postgres", autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(sql.Identifier(name)))
        try:
            connections.databases[name] = {
                **connections.databases["default"],
                "ENGINE": "django.db.backends.postgresql",
                "NAME": name,
                "HOST": os.environ["PGHOST"],
                "PORT": os.environ["PGPORT"],
                "USER": os.environ["PGUSER"],
                "PASSWORD": os.environ.get("PGPASSWORD", ""),
            }
            db = connections[name]
            try:
                ex = MigrationExecutor(db)
                ex.loader.graph = MigrationGraph()
                yield ex
            finally:
                db.close()
                del connections[name]
                del connections.databases[name]
        finally:
            admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))


@unittest.skipUnless(os.getenv("DFM_TEST_POSTGRES") == "1", "requires disposable PostgreSQL")
class PostgresTests(unittest.TestCase):
    def test_first_error_and_rollback(self):
        for problem in ("rename", "base", "callback"):
            with self.subTest(problem=problem):
                reference = self.failure(problem, None)
                for backend in ("python", "rust"):
                    self.assertEqual(self.failure(problem, backend), reference)

    def failure(self, problem, backend):
        from django.db.migrations.exceptions import InvalidBasesError

        with postgres_trial() as ex:
            calls = []

            def broken(apps, editor):
                calls.append("callback")
                raise RuntimeError("deliberate failure")

            add(ex, "notes", "a", [m.CreateModel("Entry", [pk()])])
            bad = add(
                ex,
                "notes",
                "b",
                [
                    m.RunPython(m.RunPython.noop, broken),
                    m.AddField("entry", "note", f.TextField(null=True)),
                ],
                ("notes", "a"),
            )
            move(ex, [("notes", "b")])
            before = database_shape(ex)
            if problem == "rename":
                bad.operations = [m.RenameField("entry", "absent", "new")]
                expected = FieldDoesNotExist
            elif problem == "base":
                bad.operations = [
                    m.SeparateDatabaseAndState(
                        state_operations=[
                            m.CreateModel("Child", [], bases=("notes.parent",)),
                            m.CreateModel("Parent", [pk()]),
                        ]
                    )
                ]
                expected = InvalidBasesError
            else:
                expected = RuntimeError
            ex.progress_callback = lambda name, *args: calls.append(name)
            with fast.accelerated(backend=backend) if backend else nullcontext() as stats:
                with self.assertRaises(expected) as error:
                    move(ex, [("notes", None)])
            if stats:
                self.assertEqual(stats.fallbacks, int(problem == "base"))
            if problem == "callback":
                self.assertEqual(calls.count("callback"), 1)
            else:
                self.assertEqual(calls, ["render_start"])
            self.assertEqual(database_shape(ex), before)
            return calls, str(error.exception), before

    def test_postgresql_extensions(self):
        from django.contrib.postgres.operations import TrigramExtension
        from pgvector.django import VectorExtension

        class StatefulExtension(TrigramExtension):
            def state_forwards(self, app_label, state):
                raise AssertionError

        self.assertFalse(_supported([StatefulExtension()]))
        extensions = [VectorExtension(), TrigramExtension()]
        self.assertTrue(_supported(extensions))
        expected = round_trip(postgres_trial, None, extensions=extensions)
        self.assertTrue({"vector", "pg_trgm"} <= {row[0] for row in expected[3][0]})
        self.assertFalse({"vector", "pg_trgm"} & {row[0] for row in expected[4][0]})
        for backend in ("python", "rust"):
            with self.subTest(backend=backend):
                self.assertEqual(
                    round_trip(postgres_trial, backend, extensions=extensions), expected
                )
