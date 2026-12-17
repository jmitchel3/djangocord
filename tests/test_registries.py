"""A registry reconstructed from just the surviving ModelStates can lose history."""

import os
import unittest
from contextlib import nullcontext

from django.db.migrations.executor import MigrationExecutor
from django.db.models.signals import class_prepared
from test_batches import fixture as columns
from test_compatibility import database_shape, postgres_trial
from test_leaves import child
from test_leaves import fixture as children
from test_migrations import add, f, fast, m, move, pk, trial

BASE = ("notes", "base")


def deleted_relation(database, backend, many, progress):
    with database() as ex:
        removed, latest = ("notes", "delete"), ("notes", "read")
        observed = []

        def write_relations(apps, editor):
            writer = apps.get_model("notes", "Writer")
            names = sorted(field.name for field in writer._meta.get_fields() if field.is_relation)
            observed.append(names)
            writer.objects.using(editor.connection.alias).update(audit=",".join(names) or "none")

        relation = (
            f.ManyToManyField("notes.Writer") if many else f.ForeignKey("notes.Writer", f.CASCADE)
        )
        add(
            ex,
            *BASE,
            [
                m.CreateModel("Writer", [pk(), ("audit", f.TextField())]),
                m.CreateModel("Book", [pk(), ("author", relation)]),
            ],
        )
        add(ex, *removed, [m.DeleteModel("Book")], BASE)
        add(ex, *latest, [m.RunPython(m.RunPython.noop, write_relations)], removed)

        def migrate(target):
            executor = MigrationExecutor(ex.connection, (lambda *_: None) if progress else None)
            executor.loader.graph = ex.loader.graph
            state = executor.migrate([target])
            return state.apps.get_model("notes", "Writer").objects.using(ex.connection.alias)

        migrate(latest).create(audit="before")
        before = database_shape(ex)
        with fast.accelerated(backend=backend) if backend else nullcontext() as stats:
            middle = migrate(BASE).get().audit
            after = migrate(latest).get().audit
        assert before == database_shape(ex)
        return (observed, middle, after), stats


def history(ex, case, log):
    def observe(apps, editor):
        config = apps.get_app_config("notes")
        log.append(("callback", config.label, list(config.get_models())))

    add(ex, *BASE, [m.CreateModel("Book", [pk()])])
    if case == "empty_app":
        steps = [
            [m.DeleteModel("Book")],
            [m.RunPython(m.RunPython.noop, observe)],
            [m.CreateModel("Shelf", [pk()])],
        ]
    elif case == "pending_relation":
        # The running registry can defer this reference across migration
        # boundaries. A newly constructed StateApps validates it immediately.
        child = m.CreateModel("Child", [pk(), ("parent", f.ForeignKey("notes.Parent", f.CASCADE))])
        steps = [
            [m.SeparateDatabaseAndState(state_operations=[child])],
            [m.SeparateDatabaseAndState(state_operations=[m.CreateModel("Parent", [pk()])])],
        ]
    else:
        ex.loader.graph.nodes[BASE].operations.append(m.CreateModel("Unrelated", [pk()]))
        steps = [[m.AddField("book", "title", f.TextField(null=True))]]
    parent = BASE
    for i, ops in enumerate(steps):
        key = ("notes", str(i))
        add(ex, *key, ops, parent)
        parent = key
    return [parent]


def exercise(database, case, backend):
    with database() as ex:
        log, signals, ddl = [], [], []
        latest = history(ex, case, log)
        move(ex, latest)
        before = database_shape(ex)

        def listen(sender, **kwargs):
            if sender._meta.app_label == "notes":
                signals.append(sender._meta.model_name)

        def progress(event, *args):
            log.append((event, args[0].name if args else None))
            if case == "late_listener" and event == "render_start":
                class_prepared.connect(listen)

        def capture(execute, statement, params, many, context):
            if statement.split()[0] in ("CREATE", "ALTER", "DROP"):
                ddl.append((statement, params))
            return execute(statement, params, many, context)

        ex.progress_callback = progress
        with (
            fast.accelerated(backend=backend) if backend else nullcontext() as stats,
            ex.connection.execute_wrapper(capture),
        ):
            if case == "listener":
                class_prepared.connect(listen)
            try:
                remaining = move(ex, [BASE])
            finally:
                class_prepared.disconnect(listen)
            middle = database_shape(ex)
            assert middle[1] == [BASE]
            expected = {("notes", "book")}
            if case.endswith("listener"):
                expected.add(("notes", "unrelated"))
            assert set(remaining.models) == expected
            ex.progress_callback = None
            move(ex, latest)
        assert before == database_shape(ex)
        return (log, signals, ddl, middle, before), stats


def attach_during_reverse(database, backend, when):
    with database() as ex:
        if ex.connection.vendor == "sqlite":
            children(ex, 2)
            last = ("notes", "more")
            add(ex, *last, [child("Item2"), child("Item3")], ("notes", "children"))
        else:
            last = columns(ex, count=3)
        signals = []

        def listen(sender, **kwargs):
            if sender._meta.app_label == "notes":
                signals.append(sender._meta.model_name)

        def attach(*args):
            class_prepared.connect(listen)

        def progress(event, *args):
            if event == when:
                attach()

        if when == "callback":
            add(ex, "notes", "read", [m.RunPython(m.RunPython.noop, attach)], last)
            last = ("notes", "read")
        move(ex, [last])
        before = database_shape(ex)
        with fast.accelerated(backend=backend) if backend else nullcontext() as stats:
            if when != "callback":
                ex.progress_callback = progress
            try:
                move(ex, [BASE])
            finally:
                class_prepared.disconnect(listen)
            ex.progress_callback = None
            move(ex, [last])
        assert before == database_shape(ex)
        return signals, stats


def attach_during_restore(database, backend, when):
    with database() as ex:
        children(ex, 2)
        signals = []
        restoring = False

        def listen(sender, **kwargs):
            if sender._meta.app_label == "notes":
                signals.append(sender._meta.model_name)

        def attach(*args):
            if restoring:
                class_prepared.connect(listen)

        def progress(event, *args):
            if event == "apply_success" and args[0].name == "children":
                attach()

        parent = ("notes", "children")
        if when == "callback":
            add(ex, "notes", "read", [m.RunPython(attach, m.RunPython.noop)], parent)
            parent = ("notes", "read")
        last = ("notes", "more")
        add(ex, *last, [child("Item2"), child("Item3")], parent)
        move(ex, [last])
        before = database_shape(ex)
        with fast.accelerated(backend=backend) if backend else nullcontext() as stats:
            move(ex, [BASE])
            restoring = True
            if when == "progress":
                ex.progress_callback = progress
            try:
                move(ex, [last])
            finally:
                class_prepared.disconnect(listen)
        assert before == database_shape(ex)
        return signals, stats


class RegistryTests(unittest.TestCase):
    def test_nested_deletion_falls_back_before_a_failing_callback(self):
        with trial() as ex:
            calls = []

            def fail(apps, editor):
                calls.append("reverse")
                raise RuntimeError("failed once")

            add(ex, *BASE, [m.CreateModel("Writer", [pk()]), m.CreateModel("Book", [pk()])])
            change = m.SeparateDatabaseAndState(
                state_operations=[
                    m.AddField("book", "writer", f.ForeignKey("notes.Writer", f.CASCADE)),
                    m.DeleteModel("Book"),
                ]
            )
            add(ex, "notes", "change", [change], BASE)
            add(ex, "notes", "read", [m.RunPython(m.RunPython.noop, fail)], ("notes", "change"))
            move(ex, [("notes", "read")])
            before = database_shape(ex)
            with fast.accelerated() as stats, self.assertRaisesRegex(RuntimeError, "failed once"):
                move(ex, [BASE])
            self.assertEqual(stats.fallback_reasons, {"deleted_relation": 1})
            self.assertEqual(stats.snapshots, 0)
            self.assertEqual(calls, ["reverse"])
            self.assertEqual(database_shape(ex), before)

    def test_reverse_noop_keeps_both_child_projections(self):
        with trial() as ex:
            children(ex, 2)
            add(ex, "notes", "more", [child("Item2"), child("Item3")], ("notes", "children"))
            add(
                ex,
                "notes",
                "read",
                [m.RunPython(lambda apps, editor: None, m.RunPython.noop)],
                ("notes", "more"),
            )
            latest = [("notes", "read")]
            move(ex, latest)
            before = database_shape(ex)
            with fast.accelerated() as stats:
                move(ex, [BASE])
                move(ex, latest)
            self.assertEqual((stats.ordered_snapshots, stats.projected_snapshots), (0, 2))
            self.assertEqual((stats.leaf_reversals, stats.leaf_restores), (2, 2))
            self.assertEqual(database_shape(ex), before)

    def test_empty_app_before_a_retained_branch(self):
        for backend in (None, "python", "rust"):
            with self.subTest(backend=backend), trial() as ex:
                seen = []

                def read(apps, editor, log=seen):
                    log.append(list(apps.get_app_config("a").get_models()))
                    log.append(apps.get_model("b", "Kept")._meta.label)

                add(ex, "a", "base", [m.CreateModel("Book", [pk()])])
                add(ex, "a", "delete", [m.DeleteModel("Book")], ("a", "base"))
                add(ex, "b", "kept", [m.CreateModel("Kept", [pk()])])
                add(ex, "c", "read", [m.RunPython(m.RunPython.noop, read)])
                latest = ex.loader.graph.leaf_nodes()
                move(ex, latest)
                before = database_shape(ex)
                with fast.accelerated(backend=backend) if backend else nullcontext() as stats:
                    move(ex, [("c", None), ("a", "base")])
                    self.assertEqual(database_shape(ex)[1], [("a", "base"), ("b", "kept")])
                    move(ex, latest)
                self.assertEqual(seen, [[], "b.Kept"])
                self.assertEqual(database_shape(ex), before)
                if stats:
                    self.assertEqual(stats.fallback_reasons, {"empty_app": 1})
                    self.assertEqual((stats.snapshots, stats.partial_fallbacks), (1, 1))

    def compare(self, database):
        for many in (False, True):
            for progress in (False, True):
                expected, _ = deleted_relation(database, None, many, progress)
                self.assertEqual(expected, ([["book"]], "book", "book"))
                for backend in ("python", "rust"):
                    with self.subTest(many=many, progress=progress, backend=backend):
                        actual, stats = deleted_relation(database, backend, many, progress)
                        self.assertEqual(actual, expected)
                        self.assertEqual((stats.plans, stats.snapshots), (0, 0))
                        self.assertEqual(stats.fallback_reasons, {"deleted_relation": 1})

        for case in ("empty_app", "pending_relation", "listener", "late_listener"):
            expected, _ = exercise(database, case, None)
            if case == "empty_app":
                self.assertIn(("callback", "notes", []), expected[0])
                self.assertIn(("unapply_success", "2"), expected[0])
            if case.endswith("listener"):
                self.assertEqual(expected[1], ["book", "unrelated", "book", "book"])
            for backend in ("python", "rust"):
                with self.subTest(case=case, backend=backend):
                    actual, stats = exercise(database, case, backend)
                    self.assertEqual(actual, expected)
                    listener = case.endswith("listener")
                    self.assertEqual(stats.plans, int(not listener))
                    self.assertEqual(stats.fallbacks, int(listener))
                    self.assertEqual(stats.partial_fallbacks, int(not listener))
                    reason = "class_prepared" if listener else case
                    self.assertEqual(stats.fallback_reasons, {reason: 1})

        for when in ("render_success", "unapply_start", "unapply_success", "callback"):
            expected, _ = attach_during_reverse(database, None, when)
            self.assertTrue(expected)
            for backend in ("python", "rust"):
                with self.subTest(when=when, backend=backend):
                    signals, stats = attach_during_reverse(database, backend, when)
                    self.assertEqual(signals, expected)
                    self.assertEqual((stats.ordered_snapshots, stats.projected_snapshots), (1, 1))
                    self.assertEqual(
                        stats.schema_reversals + stats.leaf_reversals,
                        int(when == "unapply_success"),
                    )

        for when in ("progress", "callback"):
            expected, _ = attach_during_restore(database, None, when)
            self.assertTrue(expected)
            for backend in ("python", "rust"):
                with self.subTest(restore=when, backend=backend):
                    signals, stats = attach_during_restore(database, backend, when)
                    self.assertEqual(signals, expected)
                    self.assertEqual(stats.schema_reversals + stats.leaf_reversals, 2)
                    self.assertEqual(stats.schema_restores + stats.leaf_restores, 0)

    def test_sqlite(self):
        self.compare(trial)

    @unittest.skipUnless(os.getenv("DFM_TEST_POSTGRES") == "1", "requires disposable PostgreSQL")
    def test_postgresql(self):
        self.compare(postgres_trial)
