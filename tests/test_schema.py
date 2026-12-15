"""PostgreSQL execution always runs through Django, even with a smaller registry."""

import os
import unittest
from contextlib import nullcontext
from unittest.mock import patch

from django.db import migrations as m
from django.db import models as f
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.migration import Migration
from django.db.migrations.state import ModelState
from django.db.models.signals import class_prepared
from test_compatibility import database_shape, postgres_trial
from test_migrations import add, move, pk

import djangocord.migrate as fast
from djangocord.migrate._schema import _requirements


class EligibilityTests(unittest.TestCase):
    def test_unsupported_members_exclude_the_entire_migration(self):
        migration = Migration("changes", "notes")
        custom = m.AddField("note", "title", f.TextField())
        custom.database_forwards = lambda *args: None
        for operation in (
            m.RunPython(m.RunPython.noop, m.RunPython.noop),
            m.RunSQL("SELECT 1", "SELECT 1"),
            m.AlterField("note", "field", f.TextField()),
            m.RenameModel("Note", "Entry"),
            custom,
        ):
            with self.subTest(operation=operation):
                migration.operations = [m.AddField("note", "body", f.TextField()), operation]
                self.assertIsNone(_requirements(migration))

    def test_scope_restores_execution_hooks_on_failure(self):
        before = (MigrationExecutor.unapply_migration, Migration.apply)
        with self.assertRaisesRegex(RuntimeError, "deliberate"):
            with fast.accelerated():
                with fast.accelerated(backend="python"):
                    self.assertIsNot(MigrationExecutor.unapply_migration, before[0])
                    self.assertIsNot(Migration.apply, before[1])
                    raise RuntimeError("deliberate")
        self.assertEqual((MigrationExecutor.unapply_migration, Migration.apply), before)


def schema_round_trip(backend):
    with postgres_trial() as ex:
        journal = []
        base = [
            m.CreateModel("Group", [pk()]),
            m.CreateModel("Author", [pk(), ("group", f.ForeignKey("notes.Group", f.CASCADE))]),
            m.CreateModel("Note", [pk()]),
            m.CreateModel("Attachment", [pk(), ("note", f.ForeignKey("notes.Note", f.CASCADE))]),
        ]
        base += [
            m.CreateModel(f"Reader{i}", [pk(), ("author", f.ForeignKey("notes.Author", f.CASCADE))])
            for i in range(20)
        ]
        add(ex, "notes", "base", base)
        add(
            ex,
            "notes",
            "fields",
            [
                m.AddField("note", "owner", f.ForeignKey("notes.Author", f.CASCADE, null=True)),
                m.AddField("note", "body", f.TextField(null=True)),
                m.AddIndex("note", f.Index(fields=["body"], name="note_body_index")),
            ],
            ("notes", "base"),
        )

        def read(apps, editor):
            note = apps.get_model("notes", "Note")
            attachment = apps.get_model("notes", "Attachment")
            author = apps.get_model("notes", "Author")
            journal.append(
                (
                    len(list(apps.get_models())),
                    note._meta.get_field("owner").remote_field.model is author,
                    attachment._meta.get_field("note").remote_field.model is note,
                    tuple(
                        note.objects.using(editor.connection.alias).values_list("body", flat=True)
                    ),
                )
            )

        add(ex, "notes", "callback", [m.RunPython(read, read)], ("notes", "fields"))
        latest = [("notes", "callback")]
        with fast.accelerated(backend=backend) if backend else nullcontext() as active:
            move(ex, latest)
            if active:
                assert not active.schema_restores and not active.schema_reversals
            before = database_shape(ex)
            with ex.connection.cursor() as cursor:
                cursor.execute("INSERT INTO notes_note (body) VALUES ('kept until reverse')")
            renders = []
            render = ModelState.render
            sql = []

            def capture(execute, statement, params, many, context):
                if statement.split()[0] in ("CREATE", "ALTER", "DROP"):
                    sql.append((statement, params))
                return execute(statement, params, many, context)

            def count(model, apps):
                renders.append(model.name)
                return render(model, apps)

            with patch.object(ModelState, "render", count), ex.connection.execute_wrapper(capture):
                remaining = move(ex, [("notes", "base")])
                assert len(remaining.models) == len(base)
                middle = database_shape(ex)
                restored = move(ex, latest)
            assert len(list(restored.apps.get_models())) == len(base)
            assert database_shape(ex) == before
            assert sql
            return (journal, before, middle, sql), active, len(renders)


@unittest.skipUnless(os.environ.get("DFM_TEST_POSTGRES") == "1", "requires disposable PostgreSQL")
class SchemaTests(unittest.TestCase):
    def test_failed_ddl_is_atomic_and_never_retried(self):
        for reversing in (True, False):
            expected = self.failing_ddl(None, reversing)
            for backend in ("rust", "python"):
                with self.subTest(backend=backend, reversing=reversing):
                    self.assertEqual(self.failing_ddl(backend, reversing), expected)

    def failing_ddl(self, backend, reversing):
        with postgres_trial() as ex:
            add(
                ex,
                "notes",
                "base",
                [
                    m.CreateModel("Entry", [pk()]),
                    m.CreateModel("Unrelated", [pk()]),
                ],
            )
            add(
                ex,
                "notes",
                "fields",
                [
                    m.AddField("entry", "x", f.TextField(null=True)),
                    m.AddField("entry", "y", f.TextField(null=True)),
                ],
                ("notes", "base"),
            )
            move(ex, [("notes", "fields")])
            attempts = []
            action = "DROP COLUMN" if reversing else "ADD COLUMN"

            def fail(execute, sql, params, many, context):
                if action in sql:
                    attempts.append(sql)
                    if len(attempts) == 2:
                        raise RuntimeError("deliberate DDL failure")
                return execute(sql, params, many, context)

            with fast.accelerated(backend=backend) if backend else nullcontext() as stats:
                if not reversing:
                    move(ex, [("notes", "base")])
                before = database_shape(ex)
                with (
                    ex.connection.execute_wrapper(fail),
                    self.assertRaisesRegex(RuntimeError, "deliberate DDL failure"),
                ):
                    move(ex, [("notes", "base" if reversing else "fields")])
            self.assertEqual(len(attempts), 2)
            self.assertEqual(database_shape(ex), before)
            if stats:
                self.assertEqual(
                    (stats.schema_reversals, stats.schema_restores), (int(not reversing), 0)
                )
            self.assertFalse(fast.installed())
            return attempts, before

    def test_create_and_restore_through_tables_and_constraints(self):
        expected = self.through_tables(None)
        for backend in ("rust", "python"):
            with self.subTest(backend=backend):
                self.assertEqual(self.through_tables(backend), expected)

    def through_tables(self, backend):
        with postgres_trial() as ex:
            add(
                ex,
                "notes",
                "base",
                [
                    m.CreateModel("Note", [pk()]),
                    m.CreateModel(
                        "Reader", [pk(), ("note", f.ForeignKey("notes.Note", f.CASCADE))]
                    ),
                ],
            )
            add(
                ex,
                "notes",
                "tags",
                [
                    m.CreateModel("Tag", [pk()]),
                    m.CreateModel(
                        "Link",
                        [
                            pk(),
                            ("note", f.ForeignKey("notes.Note", f.CASCADE)),
                            ("tag", f.ForeignKey("notes.Tag", f.CASCADE)),
                        ],
                    ),
                    m.AddField(
                        "note", "tags", f.ManyToManyField("notes.Tag", through="notes.Link")
                    ),
                    m.AddField("note", "related", f.ManyToManyField("self")),
                    m.AddConstraint(
                        "link", f.UniqueConstraint(fields=["note", "tag"], name="unique_link")
                    ),
                    m.AddIndex("link", f.Index(fields=["tag", "note"], name="link_index")),
                ],
                ("notes", "base"),
            )
            add(
                ex,
                "notes",
                "remove",
                [
                    m.RemoveConstraint("link", "unique_link"),
                    m.RemoveIndex("link", "link_index"),
                ],
                ("notes", "tags"),
            )
            latest = [("notes", "remove")]
            move(ex, latest)
            before = database_shape(ex)
            with fast.accelerated(backend=backend) if backend else nullcontext() as stats:
                move(ex, [("notes", "base")])
                middle = database_shape(ex)
                restored = move(ex, latest)
            if stats:
                self.assertEqual((stats.schema_reversals, stats.schema_restores), (2, 2))
            get = restored.apps.get_model
            note = get("notes", "Note")
            self.assertIs(note._meta.get_field("tags").remote_field.through, get("notes", "Link"))
            self.assertIs(note._meta.get_field("related").remote_field.model, note)
            self.assertIs(get("notes", "Reader")._meta.get_field("note").remote_field.model, note)
            self.assertEqual(database_shape(ex), before)
            return before, middle

    def test_projection_does_not_reach_callbacks(self):
        reference, _, stock = schema_round_trip(None)
        self.assertEqual(
            reference[0],
            [
                (24, True, True, ()),
                (24, True, True, ("kept until reverse",)),
                (24, True, True, (None,)),
            ],
        )
        for backend in ("python", "rust"):
            with self.subTest(backend=backend):
                actual, stats, renders = schema_round_trip(backend)
                self.assertEqual(reference, actual)
                self.assertEqual((stats.schema_reversals, stats.schema_restores), (1, 1))
                self.assertLess(renders, stock)

    def test_prepared_listener_keeps_full_registry(self):
        def listener(**kwargs):
            pass

        class_prepared.connect(listener)
        try:
            _, stats, _ = schema_round_trip("rust")
        finally:
            class_prepared.disconnect(listener)
        self.assertEqual((stats.schema_reversals, stats.schema_restores), (0, 0))
