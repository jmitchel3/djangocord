"""Unmigrated apps may be installed for services without supplying any models."""

import os
import unittest
from unittest.mock import patch

from django.db import connection
from django.db.migrations.state import ProjectState
from django.test.utils import override_settings
from test_batches import BASE
from test_batches import fixture as columns
from test_compatibility import database_shape, postgres_trial
from test_leaves import child
from test_leaves import fixture as children
from test_migrations import add, fast, move, shape, trial
from test_schema import schema_round_trip

from djangocord.migrate._schema import private_registry_allowed


def installed(with_models=False):
    apps = ["django.contrib.staticfiles"]
    if with_models:
        apps.append("django.contrib.contenttypes")
    return override_settings(
        INSTALLED_APPS=apps, MIGRATION_MODULES={"staticfiles": None, "contenttypes": None}
    )


class UnmigratedAppTests(unittest.TestCase):
    def test_unknown_app_is_left_for_django_to_validate(self):
        state = ProjectState(real_apps={"missing"})
        self.assertFalse(private_registry_allowed(connection, state))
        self.assertNotIn("apps", vars(state))
        with self.assertRaises(LookupError):
            _ = state.apps

    def test_checking_lazy_states_does_not_render_them(self):
        for with_models in (False, True):
            with self.subTest(with_models=with_models), installed(with_models):
                labels = {"staticfiles", "contenttypes"} if with_models else {"staticfiles"}
                state = ProjectState(real_apps=labels)
                self.assertEqual(private_registry_allowed(connection, state), not with_models)
                self.assertNotIn("apps", vars(state))
                self.assertEqual(bool(state.apps.real_models), with_models)
                self.assertEqual(private_registry_allowed(connection, state), not with_models)

    def check_registry(self, state, with_models):
        self.assertIn("staticfiles", state.real_apps)
        self.assertEqual(list(state.apps.get_app_config("staticfiles").get_models()), [])
        if with_models:
            self.assertIsNotNone(state.apps.get_model("contenttypes", "ContentType"))

    def check_round_trip(self, ex, latest, with_models):
        snapshots = []
        unapply = ex.unapply_migration

        def capture(state, migration, fake=False):
            snapshots.append(state)
            return unapply(state, migration, fake=fake)

        with patch.object(ex, "unapply_migration", capture):
            remaining = move(ex, [BASE])
        restored = move(ex, latest)
        # Inspect after the round trip so the observer cannot force a render.
        self.assertEqual(len(snapshots), 2)
        for state in [*snapshots, remaining, restored]:
            self.check_registry(state, with_models)

    def test_sqlite_reapply_preserves_empty_app_labels(self):
        for with_models in (False, True):
            for backend in ("rust", "python"):
                with (
                    self.subTest(backend=backend, with_models=with_models),
                    installed(with_models),
                    trial() as ex,
                ):
                    children(ex, 3)
                    add(ex, "notes", "more", [child("A"), child("B")], ("notes", "children"))
                    latest = [("notes", "more")]
                    move(ex, latest)
                    before = shape(ex)
                    with fast.accelerated(backend=backend) as stats:
                        self.check_round_trip(ex, latest, with_models)
                    self.assertEqual(shape(ex), before)
                    self.assertEqual(stats.leaf_reversals, 0 if with_models else 2)
                    self.assertEqual(stats.leaf_restores, 0 if with_models else 2)

    @unittest.skipUnless(os.getenv("DFM_TEST_POSTGRES") == "1", "requires disposable PostgreSQL")
    def test_postgresql_restore_batches_preserve_empty_app_labels(self):
        for with_models in (False, True):
            for backend in ("rust", "python"):
                with (
                    self.subTest(backend=backend, with_models=with_models),
                    installed(with_models),
                    postgres_trial() as ex,
                ):
                    latest = [columns(ex, count=3)]
                    move(ex, latest)
                    before = database_shape(ex)
                    with fast.accelerated(backend=backend) as stats:
                        self.check_round_trip(ex, latest, with_models)
                    self.assertEqual(database_shape(ex), before)
                    self.assertEqual(stats.projected_snapshots, 0 if with_models else 2)
                    self.assertEqual(stats.restore_batches, int(not with_models))

    @unittest.skipUnless(os.getenv("DFM_TEST_POSTGRES") == "1", "requires disposable PostgreSQL")
    def test_postgresql_schema_operations_still_reduce_rendering(self):
        with installed():
            reference, _, baseline = schema_round_trip(None)
            for backend in ("rust", "python"):
                with self.subTest(backend=backend):
                    result, stats, renders = schema_round_trip(backend)
                    self.assertEqual(result, reference)
                    self.assertGreater(stats.schema_reversals, 0)
                    self.assertGreater(stats.schema_restores, 0)
                    self.assertLess(renders, baseline)
