"""Django must validate the same historical states and commit the same writes."""

import os
import unittest
from contextlib import nullcontext
from unittest.mock import patch

from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.state import ModelState, ProjectState
from django.db.models.signals import class_prepared
from test_compatibility import database_shape, postgres_trial, state_signature
from test_migrations import add, f, fast, m, move, pk

from djangocord.migrate._schema import scalar_tables

BASE = ("notes", "base")


def column(name, model="folder"):
    return m.AddField(model, name, f.IntegerField(null=True))


def fixture(ex, *, connected=True, count=10, siblings=False):
    base = [m.CreateModel("Folder", [pk()])]
    for i in range(count):
        fields = [pk()]
        if connected:
            fields.append(("folder", f.ForeignKey("notes.Folder", f.CASCADE)))
        base.append(m.CreateModel(f"Item{i}", fields))
    add(ex, *BASE, base)
    add(ex, "notes", "one", [column("a")], BASE)
    add(ex, "notes", "two", [column("b"), column("c")], BASE if siblings else ("notes", "one"))
    return ("notes", "two")


def check(backend, capture=False, progress=True):
    with postgres_trial() as ex:
        log, statements, saved, registries, renders = [], [], [], [], []
        first = fixture(ex)

        def read(apps, editor):
            folder = apps.get_model("notes", "Folder")
            item = apps.get_model("notes", "Item0")
            assert item._meta.get_field("folder").remote_field.model is folder
            rows = list(folder.objects.using(editor.connection.alias).values_list("id", "a"))
            log.append(("read", len(list(apps.get_models())), hasattr(folder, "d"), rows))

        add(ex, "notes", "read", [m.RunPython(read, read)], first)
        add(ex, "notes", "three", [column("rank", "item0")], ("notes", "read"))
        add(ex, "notes", "four", [column("d")], ("notes", "three"))
        latest = [("notes", "four")]
        render = ModelState.render

        def observe(state, migration, fake=False):
            saved.append((migration.name, state_signature(state, bool(backend))))
            registries.append(state.apps)
            return original(state, migration, fake)

        def count(model, apps):
            renders.append(model.name)
            return render(model, apps)

        def record(execute, statement, params, many, context):
            if statement.split()[0] in ("ALTER", "CREATE", "DROP"):
                statements.append((statement, params))
            return execute(statement, params, many, context)

        with fast.accelerated(backend=backend) if backend else nullcontext() as stats:
            original = ex.unapply_migration
            start = move(ex, latest)
            if stats:
                assert not stats.schema_restores and not stats.restore_batches
            with ex.connection.cursor() as cursor:
                cursor.execute("INSERT INTO notes_folder (id, a) VALUES (42, 7)")
            before = database_shape(ex)
            if progress:
                ex.progress_callback = lambda event, *args: log.append(
                    (event, args[0].name if args else None)
                )
            with (
                patch.object(ex, "unapply_migration", observe) if capture else nullcontext(),
                patch.object(ModelState, "render", count),
                ex.connection.execute_wrapper(record),
            ):
                remaining = move(ex, [BASE])
                middle = database_shape(ex)
                restored = move(ex, latest)
            assert database_shape(ex) == before
            assert type(restored) is ProjectState
            assert state_signature(restored, True) == state_signature(start)
            if capture and stats:
                assert len({id(apps) for apps in registries}) == 5
                for apps in registries:
                    item = apps.get_model("notes", "Item0")
                    assert item._meta.get_field("folder").remote_field.model is apps.get_model(
                        "notes", "Folder"
                    )
        return (
            (log, statements, saved, before, middle, state_signature(remaining)),
            stats,
            len(renders),
        )


class ScalarEligibilityTests(unittest.TestCase):
    def test_only_simple_nullable_fields(self):
        class Custom(f.IntegerField):
            pass

        migration = m.Migration("change", "notes")
        migration.operations = [column("a")]
        self.assertEqual(scalar_tables(migration), {("notes", "folder")})
        for field in (
            f.IntegerField(),
            f.IntegerField(null=True, default=3),
            f.IntegerField(null=True, db_default=1),
            f.ForeignKey("notes.Item", f.CASCADE, null=True),
            f.DateTimeField(null=True, auto_now_add=True),
            Custom(null=True),
        ):
            with self.subTest(field=field):
                migration.operations = [column("a"), m.AddField("folder", "b", field)]
                self.assertIsNone(scalar_tables(migration))
        migration.operations = [column("a"), m.RunSQL("SELECT 1")]
        self.assertIsNone(scalar_tables(migration))
        migration.operations = [column("a")]
        migration.operations[0].state_forwards = lambda *args: None
        self.assertIsNone(scalar_tables(migration))

    def test_forward_hook_is_restored(self):
        original = MigrationExecutor._migrate_all_forwards
        with fast.accelerated():
            self.assertIsNot(MigrationExecutor._migrate_all_forwards, original)
        self.assertIs(MigrationExecutor._migrate_all_forwards, original)


@unittest.skipUnless(os.environ.get("DFM_TEST_POSTGRES") == "1", "requires disposable PostgreSQL")
class BatchTests(unittest.TestCase):
    def test_retained_branch_between_projected_snapshots(self):
        for backend in (None, "rust", "python"):
            with self.subTest(backend=backend), postgres_trial() as ex:
                # Three siblings, only two of which should be reversed.
                fixture(ex, count=2, siblings=True)
                graph = ex.loader.graph
                first = graph.nodes[("notes", "one")]
                last = add(ex, "notes", "z", [column("last")], BASE)
                move(ex, graph.leaf_nodes())
                before = database_shape(ex)
                ex.loader.applied_migrations = ex.recorder.applied_migrations()
                with fast.accelerated(backend=backend) if backend else nullcontext() as stats:
                    state = ex.migrate([], plan=[(last, True), (first, True)])
                    self.assertEqual(set(state.models["notes", "folder"].fields), {"id", "b", "c"})
                    self.assertTrue(hasattr(state.apps.get_model("notes", "Folder"), "b"))
                    self.assertEqual(database_shape(ex)[1], [BASE, ("notes", "two")])
                    move(ex, graph.leaf_nodes())
                    self.assertEqual(before, database_shape(ex))
                    if stats:
                        self.assertEqual((stats.projected_snapshots, stats.restore_batches), (2, 1))

    def test_same_operations_cannot_authorize_another_database(self):
        with postgres_trial() as ex, postgres_trial() as other:
            latest = fixture(ex, count=2)
            other.loader.graph = ex.loader.graph
            move(ex, [latest])
            with fast.accelerated() as stats:
                move(ex, [BASE])
                move(other, [latest])
                self.assertEqual(stats.schema_restores, 0)
                move(ex, [latest])
                self.assertEqual(stats.restore_batches, 1)
                self.assertEqual(database_shape(ex), database_shape(other))

    def test_fake_forward_clears_stale_restore_matches(self):
        with postgres_trial() as ex:
            latest = fixture(ex, count=2)
            move(ex, [latest])
            before = database_shape(ex)
            with fast.accelerated() as stats:
                move(ex, [BASE])
                for target in (latest, BASE):
                    ex.loader.applied_migrations = ex.recorder.applied_migrations()
                    ex.migrate([target], fake=True)
                move(ex, [latest])
                self.assertEqual(stats.schema_restores, 0)
                self.assertEqual(database_shape(ex), before)

    def test_apply_success_sees_the_complete_supplied_state(self):
        with postgres_trial() as ex:
            latest = fixture(ex, count=3)
            move(ex, [latest])
            with fast.accelerated() as stats:
                state = move(ex, [BASE])
                snapshots = []

                def observe(event, *args):
                    if event == "apply_success":
                        folder = state.apps.get_model("notes", "Folder")
                        item = state.apps.get_model("notes", "Item0")
                        self.assertIs(item._meta.get_field("folder").remote_field.model, folder)
                        self.assertEqual(len(list(state.apps.get_models())), 4)
                        snapshots.append((args[0].name, hasattr(folder, "a"), hasattr(folder, "c")))

                ex.progress_callback = observe
                ex.loader.applied_migrations = ex.recorder.applied_migrations()
                restored = ex.migrate([latest], state=state)
                self.assertIs(restored, state)
                self.assertEqual(snapshots, [("one", True, False), ("two", True, True)])
                self.assertEqual(stats.restore_batches, 1)

    def test_listener_installed_mid_batch_stops_projection(self):
        for when, name in (("apply_start", "two"), ("apply_success", "one")):
            expected = self.listen_between_steps(None, when, name)
            self.assertIn("item0", expected)
            for backend in ("python", "rust"):
                with self.subTest(when=when, backend=backend):
                    self.assertEqual(self.listen_between_steps(backend, when, name), expected)

    def listen_between_steps(self, backend, when, name):
        with postgres_trial() as ex:
            latest = fixture(ex, count=3)
            move(ex, [latest])
            before = database_shape(ex)
            prepared = []

            def listen(sender, **kwargs):
                prepared.append(sender._meta.model_name)

            def attach(event, *args):
                if event == when and args[0].name == name:
                    class_prepared.connect(listen)

            with fast.accelerated(backend=backend) if backend else nullcontext() as stats:
                move(ex, [BASE])
                ex.progress_callback = attach
                try:
                    restored = move(ex, [latest])
                finally:
                    class_prepared.disconnect(listen)
                if stats:
                    self.assertEqual(stats.schema_restores, 1)
                    self.assertEqual(stats.eligible["restore_batches"], 1)
                    self.assertEqual(stats.restore_batches, 0)
                self.assertEqual(database_shape(ex), before)
                self.assertEqual(len(list(restored.apps.get_models())), 4)
                return prepared

    def test_mixed_tables_rejoin_before_callbacks_and_on_return(self):
        for capture, progress in ((False, False), (False, True), (True, True)):
            expected, _, stock = check(None, capture, progress)
            self.assertEqual(len(expected[1]), 10)
            self.assertEqual(
                [entry for entry in expected[0] if entry[0] == "read"],
                [
                    ("read", 11, False, []),
                    ("read", 11, False, [(42, 7)]),
                    ("read", 11, False, [(42, None)]),
                ],
            )
            for backend in ("rust", "python"):
                with self.subTest(backend=backend, capture=capture, progress=progress):
                    result, stats, renders = check(backend, capture, progress)
                    self.assertEqual(expected, result)
                    # The reverse data callback may attach a listener for the
                    # first two migrations. Progress callbacks can do so earlier.
                    self.assertEqual(stats.snapshots, 5)
                    self.assertEqual(stats.ordered_snapshots, 4 if progress else 1)
                    self.assertEqual(stats.projected_snapshots, 1 if progress else 3)
                    self.assertEqual((stats.schema_reversals, stats.schema_restores), (4, 4))
                    self.assertEqual(stats.restore_batches, 2)
                    if not capture:
                        self.assertLess(renders, stock)

    def test_invalid_intermediate_field_fails_before_any_ddl(self):
        for backend in (None, "rust", "python"):
            with self.subTest(backend=backend), postgres_trial() as ex:
                latest = fixture(ex, count=2)
                move(ex, [latest])
                before = database_shape(ex)
                ex.loader.graph.nodes[latest].operations = [column("objects")]
                events = []
                ex.progress_callback = lambda event, *args, log=events: log.append(event)
                with (
                    fast.accelerated(backend=backend) if backend else nullcontext(),
                    self.assertRaisesRegex(ValueError, "objects"),
                ):
                    move(ex, [BASE])
                self.assertEqual(events, ["render_start"])
                self.assertEqual(database_shape(ex), before)

    def test_partial_commits_and_no_retry_on_failure(self):
        for reversing in (True, False):
            expected = self.failure(None, reversing)
            for backend in ("rust", "python"):
                with self.subTest(backend=backend, reversing=reversing):
                    self.assertEqual(self.failure(backend, reversing), expected)

    def failure(self, backend, reversing):
        with postgres_trial() as ex:
            latest = fixture(ex, count=2)
            move(ex, [latest])
            attempted = []

            def fail(execute, statement, params, many, context):
                if ("DROP COLUMN" if reversing else "ADD COLUMN") in statement:
                    attempted.append(statement)
                    if len(attempted) == 3:
                        raise RuntimeError("deliberate statement failure")
                return execute(statement, params, many, context)

            with fast.accelerated(backend=backend) if backend else nullcontext() as stats:
                if not reversing:
                    move(ex, [BASE])
                with (
                    ex.connection.execute_wrapper(fail),
                    self.assertRaisesRegex(RuntimeError, "deliberate"),
                ):
                    move(ex, [BASE if reversing else latest])
                partial = database_shape(ex)
                self.assertEqual(partial[1], [BASE, ("notes", "one")])
                self.assertEqual(len(attempted), 3)
                if stats:
                    self.assertEqual(stats.restore_batches, 0)
                    self.assertEqual(stats.schema_restores, int(not reversing))
                # A caller can explicitly resume at the ledger boundary.
                move(ex, [latest])
                return attempted, partial, database_shape(ex)

    def test_singles_and_isolation(self):
        for guard in ("ordinary", "scope", "changed", "listener", "disconnected"):
            with self.subTest(guard=guard), postgres_trial() as ex:
                latest = fixture(ex, connected=guard != "disconnected", count=3)
                second = ex.loader.graph.nodes[latest]
                second.operations = [column("b")]
                move(ex, [latest])
                before = database_shape(ex)
                with fast.accelerated() as stats:
                    move(ex, [BASE])
                    if guard == "scope":
                        with fast.accelerated() as other:
                            move(ex, [latest])
                        self.assertEqual(other.schema_restores, 0)
                    elif guard == "listener":

                        def observe(**kwargs):
                            pass

                        class_prepared.connect(observe)
                        try:
                            move(ex, [latest])
                        finally:
                            class_prepared.disconnect(observe)
                    else:
                        if guard == "changed":
                            second.operations = [column("b")]
                        move(ex, [latest])
                    self.assertEqual(stats.restore_batches, int(guard == "ordinary"))
                    self.assertEqual(stats.schema_restores, 2 if guard == "ordinary" else 0)
                    self.assertEqual(stats.fallbacks, int(guard == "disconnected"))
                self.assertEqual(before, database_shape(ex))
