"""Stock Django and DjangoCord must run the same forward SQL and callbacks."""

import os
import unittest
from contextlib import nullcontext
from unittest.mock import patch

from django.db import migrations as m
from django.db import models as f
from django.db.models.signals import class_prepared
from django.test.utils import override_settings
from test_compatibility import database_shape, postgres_trial, state_signature
from test_migrations import add, fast, move, pk, trial

BASE = ("notes", "initial")
LATEST = ("notes", "editions")


def creates(count, target="notes.Writer"):
    return [
        m.CreateModel(
            f"Book{i}",
            [
                pk(),
                ("author", f.ForeignKey(target, f.CASCADE)),
                ("summary", f.TextField(null=True)),
            ],
        )
        for i in range(count)
    ]


def forward_trial(factory, enabled, same_migration, *, auth=False):
    events, observations, sql = [], [], []
    with (
        override_settings(INSTALLED_APPS=["django.contrib.contenttypes", "django.contrib.auth"])
        if auth
        else nullcontext(),
        factory() as ex,
    ):
        count = 40 if auth else 12
        parent = None
        if auth:
            ex.loader.build_graph()
            (parent,) = ex.loader.graph.leaf_nodes("auth")
            move(ex, ex.loader.graph.leaf_nodes())

        def capture(execute, stmt, params, many, ctx):
            if str(stmt).startswith(("CREATE", "ALTER", "DROP")):
                sql.append((str(stmt), params))
            return execute(stmt, params, many, ctx)

        def read(apps, editor):
            if auth:
                user = apps.get_model("auth.User")
                manager = user.objects.db_manager(editor.connection.alias)
                assert manager.model is user
                manager.create(username="test", email=manager.normalize_email("me@EXAMPLE.ORG"))
                assert manager.get(username="test").email == "me@example.org"
                assert hasattr(apps.get_model("auth.Group"), "user_set")
            book = apps.get_model("notes.Book1")
            writer = apps.get_model("notes.Writer")
            obj = writer.objects.using(editor.connection.alias).create()
            book.objects.using(editor.connection.alias).create(author=obj)
            observations.append(
                (
                    book._meta.get_field("author").remote_field.model is writer,
                    sorted(
                        relation.get_accessor_name() for relation in writer._meta.related_objects
                    ),
                    obj.book1_set.using(editor.connection.alias).count(),
                )
            )

        ex.progress_callback = lambda event, *args: events.append((event, *map(str, args)))
        base = [m.CreateModel("Writer", [pk()])]
        if same_migration:
            add(ex, *LATEST, base + creates(count), parent)
        else:
            add(ex, *BASE, base, parent)
            add(ex, *LATEST, creates(count), BASE)
        add(ex, "notes", "check", [m.RunPython(read, m.RunPython.noop)], LATEST)
        with (
            fast.accelerated(forward=True, profile=True) if enabled else nullcontext() as stats,
            ex.connection.execute_wrapper(capture),
        ):
            result = move(ex, [("notes", "check")])
        assert observations == [(True, sorted(f"book{i}_set" for i in range(count)), 1)]
        return (state_signature(result, True), database_shape(ex), observations, events, sql), stats


class ForwardTests(unittest.TestCase):
    def check_parity(self, factory):
        for same in (True, False):
            with self.subTest(same_migration=same):
                stock, _ = forward_trial(factory, False, same)
                got, stats = forward_trial(factory, True, same)
                self.assertEqual(got, stock)
                self.assertEqual(stats.forward_creates, 1)
                self.assertEqual(stats.created_models, 12 + int(same))
                self.assertEqual(stats.renders, 13 if same else 14)
        stock, _ = forward_trial(factory, False, True, auth=True)
        got, stats = forward_trial(factory, True, True, auth=True)
        self.assertEqual(got, stock)
        self.assertEqual(stats.forward_creates, 1)
        self.assertEqual(stats.created_models, 41)

    def test_unrecognized_existing_manager_disables_batch(self):
        with override_settings(
            INSTALLED_APPS=["django.contrib.contenttypes", "django.contrib.auth"]
        ):
            from django.contrib.auth.models import UserManager

            for app, model, name, manager in (
                ("auth", "User", "objects", f.Manager()),
                ("auth", "User", "other", UserManager()),
                ("notes", "Other", "objects", UserManager()),
            ):
                with self.subTest(model=model, name=name, manager=type(manager)), trial() as ex:
                    add(
                        ex,
                        app,
                        "base",
                        [m.CreateModel(model, [pk()], managers=[(name, manager)])],
                    )
                    add(ex, *LATEST, [m.CreateModel("Writer", [pk()]), *creates(12)], (app, "base"))
                    with fast.accelerated(forward=True) as stats:
                        move(ex, [LATEST])
                    self.assertEqual(stats.forward_creates, 0)

    def test_sqlite_parity(self):
        self.check_parity(trial)

    @unittest.skipUnless(os.getenv("DFM_TEST_POSTGRES") == "1", "requires disposable PostgreSQL")
    def test_postgres_parity(self):
        self.check_parity(postgres_trial)

    def test_disable_install_and_legacy_behavior(self):
        with (
            patch.dict(os.environ, DJANGOCORD_MIGRATE_DISABLE="1"),
            fast.accelerated(forward=True) as stats,
        ):
            self.assertEqual(stats.backend, "disabled")
            self.assertFalse(fast.installed())
        with self.assertRaises(TypeError):
            fast.install(forward="true")
        stats = fast.install(forward=True)
        try:
            self.assertIs(stats, fast.install(forward=True))
            with self.assertRaises(RuntimeError):
                fast.install()
        finally:
            fast.uninstall()
        with trial() as ex:
            add(ex, *BASE, [m.CreateModel("Writer", [pk()])] + creates(10))
            with fast.accelerated(profile=True) as stats:
                move(ex, [BASE])
            self.assertEqual(stats.forward_creates, 0)
            self.assertGreater(stats.renders, 11)

    def test_progress_observer_attaches_at_apply_start(self):
        seen = []

        def receiver(sender, **kwargs):
            seen.append(sender.__name__)

        def progress(event, *args):
            if event == "apply_start":
                class_prepared.connect(receiver, weak=False)

        try:
            with trial() as ex, fast.accelerated(forward=True) as stats:
                ex.progress_callback = progress
                add(ex, *BASE, [m.CreateModel("Writer", [pk()])] + creates(5))
                move(ex, [BASE])
                self.assertEqual(stats.forward_creates, 0)
                self.assertGreater(seen.count("Writer"), 1)
        finally:
            class_prepared.disconnect(receiver)

    def test_delegates_unknown_shapes_and_routers(self):
        class CustomField(f.TextField):
            pass

        for name in ("custom", "operation", "mixed", "router", "unconnected", "small", "fake"):
            with self.subTest(reason=name), trial() as ex, fast.accelerated(forward=True) as stats:
                ops = [m.CreateModel("Writer", [pk()])] + creates(6)
                if name == "custom":
                    ops[-1].fields.append(("body", CustomField(null=True)))
                elif name == "operation":
                    ops[-1].state_forwards = ops[-1].state_forwards
                elif name == "mixed":
                    ops.append(m.RunPython(m.RunPython.noop))
                elif name == "unconnected":
                    ops = [m.CreateModel(f"Other{i}", [pk()]) for i in range(8)]
                elif name == "small":
                    ops = ops[:2]
                add(ex, *BASE, ops)
                with (
                    override_settings(DATABASE_ROUTERS=[object()])
                    if name == "router"
                    else nullcontext()
                ):
                    ex.migrate([BASE], fake=name == "fake")
                self.assertEqual(stats.forward_creates, 0)
                self.assertEqual(sorted(ex.recorder.applied_migrations()), [BASE])

    def test_no_retry_on_failure(self):
        with trial() as ex, fast.accelerated(forward=True) as stats:
            add(ex, *BASE, [m.CreateModel("Writer", [pk()])] + creates(6))
            calls = []

            def reject(execute, stmt, params, many, ctx):
                if stmt.startswith('CREATE TABLE "notes_book2"'):
                    calls.append(stmt)
                    raise RuntimeError("schema failure")
                return execute(stmt, params, many, ctx)

            with (
                self.assertRaisesRegex(RuntimeError, "schema failure"),
                ex.connection.execute_wrapper(reject),
            ):
                move(ex, [BASE])
            self.assertEqual(len(calls), 1)
            self.assertEqual(stats.eligible, {"forward_creates": 1})
            self.assertEqual(stats.forward_creates, 0)
            self.assertNotIn(BASE, ex.recorder.applied_migrations())
