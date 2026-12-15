"""Check independent SQLite model creation against unpatched Django."""

import unittest
from contextlib import nullcontext
from unittest.mock import patch

from django.db.migrations.state import ModelState, ProjectState
from django.db.models.signals import class_prepared
from django.test.utils import override_settings
from test_compatibility import state_signature
from test_migrations import add, f, fast, m, move, pk, shape, trial

from djangocord.migrate._leaves import leaf_parent


def child(name, target="notes.Folder", **kwargs):
    return m.CreateModel(
        name,
        [
            pk(),
            ("folder", f.ForeignKey(target, f.CASCADE, **kwargs)),
            ("title", f.TextField(null=True)),
        ],
    )


def fixture(ex, count):
    add(ex, "notes", "base", [m.CreateModel("Other", [pk()]), m.CreateModel("Folder", [pk()])])
    return add(
        ex,
        "notes",
        "children",
        [child(f"Item{i}") for i in range(count)],
        ("notes", "base"),
    )


def check_links(apps, count):
    folder = apps.get_model("notes", "Folder")
    assert len(list(apps.get_models())) == count + 2
    assert len(folder._meta.related_objects) == count
    for i in range(count):
        item = apps.get_model("notes", f"Item{i}")
        assert item._meta.get_field("folder").remote_field.model is folder
        assert getattr(folder, f"item{i}_set").rel.related_model is item


def run_children(backend, count=15):
    with trial() as ex:
        fixture(ex, count)
        log = []
        ddl = []
        renders = []

        def inspect(apps, editor):
            check_links(apps, count)
            log.append(("callback", len(list(apps.get_models()))))

        add(ex, "notes", "read", [m.RunPython(inspect, inspect)], ("notes", "children"))
        latest = [("notes", "read")]
        render = ModelState.render

        def capture(model, apps):
            renders.append(model.name)
            return render(model, apps)

        def record(execute, statement, params, many, context):
            if statement.split()[0] in ("CREATE", "ALTER", "DROP"):
                ddl.append((statement, params))
            return execute(statement, params, many, context)

        with fast.accelerated(backend=backend) if backend else nullcontext() as stats:
            initial = move(ex, latest)
            if stats:
                assert not stats.leaf_restores
            before = shape(ex)
            with ex.connection.cursor() as cursor:
                cursor.execute("INSERT INTO notes_folder (id) VALUES (42)")
            ex.progress_callback = lambda event, *args: log.append(
                (event, args[0].name if args else None)
            )
            with patch.object(ModelState, "render", capture), ex.connection.execute_wrapper(record):
                remaining = move(ex, [("notes", "base")])
                middle = shape(ex)
                parent = remaining.apps.get_model("notes", "Folder")
                restored = move(ex, latest)
            assert shape(ex) == before
            assert not hasattr(parent, "item0_set")
            assert len(remaining.models) == 2
            check_links(restored.apps, count)
            assert list(restored.models) == list(initial.models)
            assert state_signature(restored, True) == state_signature(initial)
            with ex.connection.cursor() as cursor:
                cursor.execute("SELECT id FROM notes_folder")
                assert cursor.fetchall() == [(42,)]
        return (before, middle, log, ddl), stats, len(renders)


class LeafTests(unittest.TestCase):
    def test_full_states_sql_and_callbacks_match_with_fewer_renders(self):
        expected, _, stock = run_children(None)
        self.assertEqual(len(expected[-1]), 45)
        for backend in ("rust", "python"):
            with self.subTest(backend=backend):
                result, stats, renders = run_children(backend)
                self.assertEqual(expected, result)
                self.assertEqual(stats.projected_snapshots, 1)
                self.assertEqual((stats.leaf_reversals, stats.leaf_restores), (1, 1))
                self.assertLess(renders, stock // 2)

    def test_eligibility_is_all_or_nothing(self):
        class Custom(f.IntegerField):
            pass

        with trial() as ex:
            migration = fixture(ex, 2)
            state = move(ex, [("notes", "base")])
            self.assertEqual(leaf_parent(ex.connection, migration, state), ("notes", "folder"))
            custom = child("Custom")
            custom.fields.append(("extra", Custom()))
            overridden = child("Overridden")
            overridden.database_backwards = lambda *args: None
            for op in (
                child("Folder"),
                child("First"),
                child("Second", "notes.First"),
                child("Second", "notes.Other"),
                child("Second", "self"),
                child("Second", "notes.Missing"),
                child("Second", related_name="special"),
                m.CreateModel("Join", [pk(), ("items", f.ManyToManyField("notes.Folder"))]),
                m.CreateModel(
                    "Singleton", [pk(), ("owner", f.OneToOneField("notes.Folder", f.CASCADE))]
                ),
                m.RunPython(m.RunPython.noop),
                overridden,
                custom,
            ):
                with self.subTest(operation=op):
                    migration.operations = [child("First"), op]
                    self.assertIsNone(leaf_parent(ex.connection, migration, state))

    def test_observers_and_separate_scopes_use_full_states(self):
        def listen(**kwargs):
            pass

        for guard in ("routers", "listener", "scope"):
            with self.subTest(guard=guard), trial() as ex:
                fixture(ex, 4)
                latest = [("notes", "children")]
                move(ex, latest)
                if guard == "listener":
                    class_prepared.connect(listen)
                try:
                    with fast.accelerated() as stats:
                        if guard == "scope":
                            move(ex, [("notes", "base")])
                            with fast.accelerated() as other:
                                restored = move(ex, latest)
                            self.assertEqual(other.leaf_restores, 0)
                            self.assertEqual(stats.leaf_reversals, 1)
                        else:
                            routers = [object()] if guard == "routers" else []
                            with override_settings(DATABASE_ROUTERS=routers):
                                move(ex, [("notes", "base")])
                                restored = move(ex, latest)
                            self.assertEqual(stats.leaf_reversals, 0)
                        self.assertEqual(stats.leaf_restores, 0)
                        self.assertIs(type(restored), ProjectState)
                        check_links(restored.apps, 4)
                finally:
                    class_prepared.disconnect(listen)

    def test_errors_abort_without_retrying_ddl(self):
        for reversing in (True, False):
            expected = self.failed_change(None, reversing)
            for backend in ("rust", "python"):
                with self.subTest(reversing=reversing, backend=backend):
                    self.assertEqual(self.failed_change(backend, reversing), expected)

    def failed_change(self, backend, reversing):
        with trial() as ex:
            fixture(ex, 4)
            move(ex, [("notes", "children")])
            attempts = []

            def fail(execute, statement, params, many, context):
                if statement.startswith("DROP TABLE" if reversing else "CREATE TABLE"):
                    attempts.append(statement)
                    if len(attempts) == 2:
                        raise RuntimeError("deliberate SQLite failure")
                return execute(statement, params, many, context)

            with fast.accelerated(backend=backend) if backend else nullcontext() as stats:
                if not reversing:
                    move(ex, [("notes", "base")])
                before = shape(ex)
                with (
                    ex.connection.execute_wrapper(fail),
                    self.assertRaisesRegex(RuntimeError, "deliberate"),
                ):
                    move(ex, [("notes", "base" if reversing else "children")])
                self.assertEqual(shape(ex), before)
                if stats:
                    self.assertEqual(
                        (stats.leaf_reversals, stats.leaf_restores), (int(not reversing), 0)
                    )
            self.assertEqual(len(attempts), 2)
            return before, attempts
