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
        def hooks():
            return (
                MigrationExecutor.unapply_migration,
                Migration.apply,
                Migration.unapply,
                ModelState.render,
            )

        before = hooks()
        with self.assertRaisesRegex(RuntimeError, "deliberate"):
            with fast.accelerated():
                with fast.accelerated(backend="python", profile=True):
                    for original, active in zip(before, hooks(), strict=True):
                        self.assertIsNot(original, active)
                    raise RuntimeError("deliberate")
        self.assertEqual(hooks(), before)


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


def mixed_history(ex, count, callbacks):
    base = [
        m.CreateModel("Author", [pk()]),
        m.CreateModel(
            "Book",
            [pk(), ("author", f.ForeignKey("notes.Author", f.CASCADE)), ("slug", f.TextField())],
        ),
    ]
    base.extend(
        m.CreateModel(f"Reader{i}", [pk(), ("author", f.ForeignKey("notes.Author", f.CASCADE))])
        for i in range(count)
    )
    add(ex, "notes", "base", base)

    def read(apps, editor):
        book = apps.get_model("notes", "Book")
        review = apps.get_model("notes", "Review")
        assert review._meta.get_field("book").remote_field.model is book
        assert len(list(apps.get_models())) == count + 3
        callbacks.append(
            list(book.objects.using(editor.connection.alias).values_list("slug", flat=True))
        )

    parent = ("notes", "base")
    for name, op in [
        ("index", m.AddIndex("book", f.Index(fields=["slug"], name="book_slug_idx"))),
        ("unique", m.AddConstraint("book", f.UniqueConstraint(fields=["slug"], name="slug_uniq"))),
        (
            "review",
            m.CreateModel("Review", [pk(), ("book", f.ForeignKey("notes.Book", f.CASCADE))]),
        ),
        (
            "owner",
            m.AddField("review", "owner", f.ForeignKey("notes.Author", f.CASCADE, null=True)),
        ),
        ("read", m.RunPython(read, read)),
        ("remove_unique", m.RemoveConstraint("book", "slug_uniq")),
        ("remove_index", m.RemoveIndex("book", "book_slug_idx")),
    ]:
        add(ex, "notes", name, [op], parent)
        parent = ("notes", name)
    return [parent]


def mixed_round_trip(backend, *, observe=False, count=12):
    with postgres_trial() as ex:
        callbacks, statements, events, seen, renders = [], [], [], [], []
        latest = mixed_history(ex, count, callbacks)
        move(ex, latest)
        with ex.connection.cursor() as cursor:
            cursor.execute("INSERT INTO notes_author (id) VALUES (1)")
            cursor.execute("INSERT INTO notes_book (id, author_id, slug) VALUES (1, 1, 'keep')")
        before = database_shape(ex)
        render = ModelState.render

        def snapshot(state, migration, fake=False):
            events.append(migration.name)
            if observe:
                seen.append(
                    (migration.name, sorted(model._meta.label for model in state.apps.get_models()))
                )
                book = state.apps.get_model("notes", "Book")
                assert book._meta.get_field("author").remote_field.model is state.apps.get_model(
                    "notes", "Author"
                )
            return unapply(state, migration, fake=fake)

        def count_render(model, apps):
            renders.append(model.name)
            return render(model, apps)

        def record(execute, statement, params, many, context):
            if statement.split()[0] in ("CREATE", "ALTER", "DROP"):
                statements.append((statement, params))
            return execute(statement, params, many, context)

        with (
            patch.object(ModelState, "render", count_render),
            ex.connection.execute_wrapper(record),
            fast.accelerated(backend=backend) if backend else nullcontext() as stats,
        ):
            unapply = ex.unapply_migration
            with patch.object(ex, "unapply_migration", snapshot):
                move(ex, [("notes", "base")])
            middle = database_shape(ex)
            move(ex, latest)
        assert before == database_shape(ex)
        assert callbacks == [[], ["keep"], ["keep"]]
        return (before, middle, statements, events, seen, callbacks), stats, len(renders)


@unittest.skipUnless(os.environ.get("DFM_TEST_POSTGRES") == "1", "requires disposable PostgreSQL")
class SchemaTests(unittest.TestCase):
    def test_deferred_snapshot_still_validates_before_any_ddl(self):
        for backend in (None, "python", "rust"):
            with self.subTest(backend=backend), postgres_trial() as ex:
                latest = mixed_history(ex, 2, [])
                move(ex, latest)
                before = database_shape(ex)
                # A default rules out the scalar projection. This would be a
                # local, deferred schema reversal if the model were valid.
                invalid = m.AddField("book", "objects", f.TextField(null=True, default="x"))
                ex.loader.graph.nodes[("notes", "remove_unique")].operations = [invalid]
                statements = []

                def record(execute, sql, params, many, context, log=statements):
                    if sql.split()[0] in ("CREATE", "ALTER", "DROP"):
                        log.append(sql)
                    return execute(sql, params, many, context)

                with (
                    fast.accelerated(backend=backend) if backend else nullcontext() as stats,
                    ex.connection.execute_wrapper(record),
                    self.assertRaisesRegex(ValueError, "objects"),
                ):
                    move(ex, [("notes", "base")])
                self.assertEqual(statements, [])
                self.assertEqual(database_shape(ex), before)
                if stats:
                    self.assertEqual(stats.deferred_snapshots, 1)
                    self.assertEqual(stats.schema_reversals, 0)

    def test_deferred_snapshots_render_in_full_only_for_observers(self):
        expected, _, _ = mixed_round_trip(None)
        observed, _, _ = mixed_round_trip(None, observe=True)
        for backend in ("python", "rust"):
            with self.subTest(backend=backend):
                actual, stats, renders = mixed_round_trip(backend)
                visible, _, forced = mixed_round_trip(backend, observe=True)
                self.assertEqual(actual, expected)
                self.assertEqual(visible, observed)
                # Only the two removals precede the reverse callback. The
                # callback may install a listener for all subsequent steps.
                self.assertEqual(stats.snapshots, 7)
                self.assertEqual(stats.ordered_snapshots, 3)
                self.assertEqual((stats.full_snapshots, stats.deferred_snapshots), (2, 2))
                self.assertEqual(stats.schema_reversals, 6)
                self.assertEqual(forced - renders, 2 * 15)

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
