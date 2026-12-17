"""Forward replay with real SQL, outside callbacks and failure boundaries."""

import importlib.util
import os
import subprocess
import sys
import unittest
from contextlib import nullcontext

from django.db import migrations as m
from django.db import models as f
from django.db.models.signals import class_prepared
from test_compatibility import database_shape, postgres_trial, state_signature
from test_migrations import add, fast, move, pk, trial

from djangocord.migrate._schema import _observable_preparations
from djangocord.migrate._stream import _ordinary

BASE = ("notes", "base")
FINAL = ("notes", "finish")


class FieldAndSignalTests(unittest.TestCase):
    def test_nonstandard_fields(self):
        class RenderField(f.CharField):
            def contribute_to_class(self, *args, **kwargs):
                super().contribute_to_class(*args, **kwargs)

        class FormOnly(f.CharField):
            def formfield(self, *args, **kwargs):
                return super().formfield(*args, **kwargs)

        self.assertTrue(_ordinary(FormOnly(max_length=3)))
        self.assertFalse(_ordinary(RenderField(max_length=3)))

    @unittest.skipUnless(
        importlib.util.find_spec("simple_history"), "requires django-simple-history"
    )
    def test_only_inert_receivers_on_the_verified_version_are_eligible(self):
        check = """
from django.conf import settings
settings.configure(INSTALLED_APPS=["django.contrib.contenttypes"],SECRET_KEY="tests")
import django
django.setup()
import simple_history
from simple_history.models import HistoricalRecords
from django.contrib.contenttypes.models import ContentType
from django.db.models.signals import class_prepared
from djangocord.migrate._schema import _observable_preparations
from unittest.mock import patch

history=HistoricalRecords()
history.cls=ContentType
class_prepared.connect(history.finalize,weak=False)
assert _observable_preparations() is (simple_history.__version__!="3.13.0")
history.inherit=True
assert _observable_preparations()
history.inherit=False
with patch.object(simple_history,"__version__","untested"):
    assert _observable_preparations()
class_prepared.connect(lambda **kwargs: None,weak=False)
assert _observable_preparations()
"""
        subprocess.run([sys.executable, "-c", check], check=True, timeout=60)

    def test_unrecognized_signal_always_disables_projection(self):
        def receiver(**kwargs):
            pass

        class_prepared.connect(receiver, weak=False)
        try:
            self.assertTrue(_observable_preparations())
        finally:
            class_prepared.disconnect(receiver)


def initial(count=12):
    return [
        m.CreateModel("Writer", [pk(), ("title", f.CharField(max_length=20))]),
        m.CreateModel("Reader", [pk()]),
        *[
            m.CreateModel(f"Book{i}", [pk(), ("writer", f.ForeignKey("notes.Writer", f.CASCADE))])
            for i in range(count)
        ],
    ]


def execute(mode, database):
    with database() as ex:
        calls, ddl, retained = [], [], []
        add(ex, *BASE, initial())
        move(ex, [BASE])

        def read(apps, editor):
            writer = apps.get_model("notes.Writer")
            reader = apps.get_model("notes.Reader")
            book = apps.get_model("notes.Book0")
            link = apps.get_model("notes.Link")
            assert book._meta.get_field("writer").remote_field.model is writer
            assert link._meta.get_field("reader").remote_field.model is reader
            assert len(list(apps.get_models())) == 15
            assert hasattr(writer, "book11_set")
            calls.append((hasattr(writer, "extra"), hasattr(book, "owner"), hasattr(link, "score")))
            retained.append(apps)

        def capture(execute, statement, params, many, context):
            if str(statement).startswith(("ALTER", "CREATE", "DROP")):
                ddl.append((str(statement), params))
            return execute(statement, params, many, context)

        first = ("notes", "fields")
        add(
            ex,
            *first,
            [
                m.AddField("writer", "extra", f.IntegerField(null=True)),
                m.CreateModel("Link", [pk(), ("reader", f.ForeignKey("notes.Reader", f.CASCADE))]),
                m.AddField("book0", "owner", f.ForeignKey("notes.Reader", f.CASCADE, null=True)),
                m.AlterField("writer", "title", f.CharField(max_length=50)),
                m.AddField("link", "book", f.ForeignKey("notes.Book0", f.CASCADE, null=True)),
                m.AddIndex("writer", f.Index(fields=["extra"], name="writer_extra_idx")),
                m.AddConstraint(
                    "writer",
                    f.CheckConstraint(condition=f.Q(extra__gte=0), name="writer_extra_nonnegative"),
                ),
                m.AlterUniqueTogether("link", {("book", "reader")}),
            ],
            BASE,
        )
        add(
            ex,
            *FINAL,
            [
                m.RunPython(read),
                m.RemoveConstraint("writer", "writer_extra_nonnegative"),
                m.RemoveIndex("writer", "writer_extra_idx"),
                m.RemoveField("writer", "extra"),
                m.RemoveField("book0", "owner"),
                m.AddField("link", "score", f.IntegerField(null=True)),
                m.RunPython(read),
                m.AddField("writer", "last", f.IntegerField(null=True)),
            ],
            first,
        )
        with (
            fast.accelerated(forward=True, backend=mode) if mode else nullcontext() as stats,
            ex.connection.execute_wrapper(capture),
        ):
            state = move(ex, [FINAL])
        assert calls == [(True, True, False), (False, False, True)]
        assert hasattr(retained[0].get_model("notes.Writer"), "extra")
        assert not hasattr(retained[1].get_model("notes.Writer"), "last")
        assert hasattr(state.apps.get_model("notes.Writer"), "last")
        # Django may leave old FK class objects in a delayed scalar state.
        # Materialize it as migrate does before post_migrate receivers run.
        state.clear_delayed_apps_cache()
        return (database_shape(ex), state_signature(state, True), calls, ddl), stats


def writer_columns(ex):
    db = ex.connection
    with db.cursor() as cursor:
        return {col.name for col in db.introspection.get_table_description(cursor, "notes_writer")}


class ForwardStreamChecks:
    def test_full_sql_state_and_callback_parity(self):
        reference, _ = execute(None, self.database)
        for backend in ("rust", "python"):
            with self.subTest(backend=backend):
                got, stats = execute(backend, self.database)
                self.assertEqual(got, reference)
                self.assertEqual(stats.forward_operations, 13)
                self.assertEqual(stats.forward_joins, 2)

    def test_failure_never_retries_and_unwinds_scope(self):
        with self.database() as ex:
            add(ex, *BASE, initial())
            move(ex, [BASE])
            start = database_shape(ex)
            add(
                ex,
                *FINAL,
                [
                    m.AddField("writer", "first", f.IntegerField(null=True)),
                    m.AddField("writer", "second", f.IntegerField(null=True)),
                ],
                BASE,
            )
            attempts = []

            def fail(execute, sql, params, many, context):
                if str(sql).startswith("ALTER TABLE"):
                    attempts.append(sql)
                    if len(attempts) == 2:
                        raise RuntimeError("statement rejected")
                return execute(sql, params, many, context)

            with (
                self.assertRaisesRegex(RuntimeError, "statement rejected"),
                fast.accelerated(forward=True) as stats,
                ex.connection.execute_wrapper(fail),
            ):
                move(ex, [FINAL])
            self.assertEqual(len(attempts), 2)
            self.assertEqual(stats.forward_operations, 1)
            self.assertEqual(database_shape(ex), start)
            self.assertFalse(fast.installed())

    def test_progress_and_late_listener_fallback(self):
        def listener(sender, **kwargs):
            rendered.append(sender.__name__)

        def listen(apps, editor):
            class_prepared.connect(listener, weak=False)

        try:
            with self.database() as ex:
                add(ex, *BASE, initial())
                move(ex, [BASE])
                add(
                    ex,
                    *FINAL,
                    [
                        m.AddField("writer", "before", f.IntegerField(null=True)),
                        m.AddField("writer", "another", f.IntegerField(null=True)),
                        m.RunPython(listen),
                        m.AddField("writer", "after", f.IntegerField(null=True)),
                        m.AddField("writer", "last", f.IntegerField(null=True)),
                    ],
                    BASE,
                )
                rendered = []
                with fast.accelerated(forward=True) as stats:
                    move(ex, [FINAL])
                self.assertEqual(stats.forward_operations, 2)
                self.assertIn("Book11", rendered)
        finally:
            class_prepared.disconnect(listener)

    def test_unmodified_executor_for_custom_progress_and_fake_modes(self):
        for mode in ("callback", "fake", "fake_initial"):
            with self.subTest(mode=mode), self.database() as ex:
                add(ex, *BASE, initial())
                move(ex, [BASE])
                add(
                    ex,
                    *FINAL,
                    [
                        m.AddField("writer", "new", f.IntegerField(null=True)),
                        m.AddField("writer", "another", f.IntegerField(null=True)),
                    ],
                    BASE,
                )
                ex.loader.applied_migrations = ex.recorder.applied_migrations()
                events = []
                if mode == "callback":
                    ex.progress_callback = lambda event, *_, seen=events: seen.append(event)
                with fast.accelerated(forward=True) as stats:
                    ex.migrate([FINAL], fake=mode == "fake", fake_initial=mode == "fake_initial")
                self.assertEqual(stats.forward_operations, 0)
                self.assertEqual(stats.forward_joins, 0)
                if mode == "callback":
                    self.assertEqual(
                        events, ["render_start", "render_success", "apply_start", "apply_success"]
                    )
                self.assertIn(FINAL, ex.recorder.applied_migrations())
                self.assertEqual("new" in writer_columns(ex), mode != "fake")

    def test_nonatomic_error_retains_only_committed_sql(self):
        def failed(mode):
            with self.database() as ex:
                add(ex, *BASE, initial())
                move(ex, [BASE])
                migration = add(
                    ex,
                    *FINAL,
                    [
                        m.AddField("writer", "first", f.IntegerField(null=True)),
                        m.AddField("writer", "second", f.IntegerField(null=True)),
                    ],
                    BASE,
                )
                migration.atomic = False
                attempts = []

                def fail(execute, sql, params, many, context):
                    if str(sql).startswith("ALTER TABLE"):
                        attempts.append(str(sql))
                        if len(attempts) == 2:
                            raise RuntimeError("second DDL rejected")
                    return execute(sql, params, many, context)

                with (
                    self.assertRaisesRegex(RuntimeError, "second DDL rejected"),
                    fast.accelerated(forward=True) if mode else nullcontext() as stats,
                    ex.connection.execute_wrapper(fail),
                ):
                    move(ex, [FINAL])
                if stats:
                    self.assertEqual(stats.forward_operations, 1)
                shape, applied = database_shape(ex)
                self.assertIn("first", writer_columns(ex))
                self.assertNotIn("second", writer_columns(ex))
                self.assertNotIn(FINAL, applied)
                self.assertEqual(len(attempts), 2)
                return shape, applied, attempts

        self.assertEqual(failed(True), failed(False))

    def test_fk_retarget_cycles_automatic_through_and_custom_observer(self):
        def trial(mode):
            with self.database() as ex:
                add(ex, *BASE, initial())
                move(ex, [BASE])
                recorded = []

                class Observe(m.RunPython):
                    def database_forwards(self, app_label, schema_editor, from_state, to_state):
                        recorded.append(state_signature(from_state, True))
                        recorded.append(state_signature(to_state, True))
                        super().database_forwards(app_label, schema_editor, from_state, to_state)

                def check(apps, editor):
                    book = apps.get_model("notes.Book0")
                    writer = apps.get_model("notes.Writer")
                    reader = apps.get_model("notes.Reader")
                    group = apps.get_model("notes.Group")
                    self.assertIs(book._meta.get_field("writer").remote_field.model, reader)
                    self.assertIs(group._meta.get_field("items").remote_field.model, book)
                    self.assertIs(reader._meta.get_field("group").remote_field.model, group)
                    self.assertIs(writer._meta.get_field("editor").remote_field.model, writer)
                    self.assertIsNotNone(apps.get_model("notes.Book11"))
                    self.assertFalse(hasattr(writer, "book0_set"))

                add(
                    ex,
                    *FINAL,
                    [
                        m.CreateModel("Group", [pk(), ("items", f.ManyToManyField("notes.Book0"))]),
                        m.AddField(
                            "reader", "group", f.ForeignKey("notes.Group", f.CASCADE, null=True)
                        ),
                        m.AddField("writer", "editor", f.ForeignKey("self", f.CASCADE, null=True)),
                        m.AlterField("book0", "writer", f.ForeignKey("notes.Reader", f.CASCADE)),
                        m.AddField("group", "rating", f.IntegerField(null=True)),
                        m.RemoveField("group", "rating"),
                        Observe(check),
                        m.AddField("reader", "joined", f.IntegerField(null=True)),
                    ],
                    BASE,
                )
                with fast.accelerated(forward=True) if mode else nullcontext() as stats:
                    state = move(ex, [FINAL])
                if stats:
                    self.assertEqual(stats.forward_operations, 5)
                state.clear_delayed_apps_cache()
                return recorded, database_shape(ex), state_signature(state, True)

        self.assertEqual(trial(True), trial(False))

    def test_skip_disconnected_edits_and_isolated_operations(self):
        with self.database() as ex:
            add(ex, *BASE, initial())
            move(ex, [BASE])
            add(
                ex,
                *FINAL,
                [
                    *[m.AddField("reader", f"n{i}", f.IntegerField(null=True)) for i in range(20)],
                    m.AddField("writer", "first", f.IntegerField(null=True)),
                    m.RunPython(m.RunPython.noop),
                    m.AddField("writer", "second", f.IntegerField(null=True)),
                ],
                BASE,
            )
            with fast.accelerated(forward=True) as stats:
                move(ex, [FINAL])
            self.assertEqual(stats.forward_operations, 0)
            self.assertEqual(stats.forward_joins, 0)

    def test_dense_edits_across_migrations_share_one_rebuild(self):
        with self.database() as ex:
            add(ex, *BASE, initial())
            move(ex, [BASE])
            middle = ("notes", "fields")
            add(ex, *middle, [m.AddField("writer", "first", f.IntegerField(null=True))], BASE)
            add(ex, *FINAL, [m.AddField("writer", "second", f.IntegerField(null=True))], middle)
            with fast.accelerated(forward=True) as stats:
                state = move(ex, [FINAL])
            self.assertEqual(stats.forward_operations, 2)
            self.assertEqual(stats.forward_joins, 1)
            self.assertEqual(set(ex.recorder.applied_migrations()), {BASE, middle, FINAL})
            self.assertTrue({"first", "second"} <= writer_columns(ex))
            self.assertTrue(hasattr(state.apps.get_model("notes.Writer"), "book11_set"))


@unittest.skipUnless(os.getenv("DFM_TEST_POSTGRES") == "1", "requires disposable PostgreSQL")
class ForwardStreamTests(ForwardStreamChecks, unittest.TestCase):
    database = staticmethod(postgres_trial)


class SQLiteForwardStreamTests(ForwardStreamChecks, unittest.TestCase):
    database = staticmethod(trial)

    def test_remake_referencing_table_and_run_callable_default_once_per_django_call(self):
        def migrate(enabled):
            with trial() as ex:
                calls, sql = [], []

                def default():
                    calls.append("default")
                    return 42

                def capture(execute, statement, params, many, context):
                    if str(statement).startswith(("ALTER", "CREATE", "DROP", "INSERT")):
                        sql.append(str(statement))
                    return execute(statement, params, many, context)

                add(
                    ex,
                    *BASE,
                    [
                        *initial(),
                        m.CreateModel(
                            "Edition", [pk(), ("book", f.ForeignKey("notes.Book0", f.CASCADE))]
                        ),
                    ],
                )
                state = move(ex, [BASE])
                state.apps.get_model("notes.Writer").objects.create(title="before")
                add(
                    ex,
                    *FINAL,
                    [
                        m.AddField("writer", "first", f.IntegerField(null=True)),
                        m.AddField("writer", "second", f.IntegerField(null=True)),
                        m.AlterField("book0", "id", f.CharField(primary_key=True, max_length=12)),
                        m.AddField("writer", "third", f.IntegerField(null=True)),
                        m.AddField("writer", "fourth", f.IntegerField(null=True)),
                        m.AddField("writer", "value", f.IntegerField(default=default)),
                    ],
                    BASE,
                )
                with (
                    fast.accelerated(forward=True) if enabled else nullcontext() as stats,
                    ex.connection.execute_wrapper(capture),
                ):
                    result = move(ex, [FINAL])
                if stats:
                    self.assertEqual(stats.forward_operations, 4)
                    self.assertEqual(stats.forward_joins, 2)
                self.assertTrue(calls)
                self.assertTrue(any("new__notes_edition" in stmt for stmt in sql))
                self.assertEqual(result.apps.get_model("notes.Writer").objects.get().value, 42)
                return calls, sql, database_shape(ex)

        self.assertEqual(migrate(True), migrate(False))
