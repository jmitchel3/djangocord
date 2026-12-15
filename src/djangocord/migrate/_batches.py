"""Scoped PostgreSQL reapplication of consecutive scalar changes."""

from contextvars import ContextVar
from itertools import groupby

from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.migration import Migration
from django.db.migrations.state import ProjectState

from ._planner import edges
from ._schema import private_registry_allowed, projection, scalar_selection, scalar_tables

_current = ContextVar("djangocord_migrate_batch", default=None)


def restore_key(connection, migration):
    # Executors reload migration classes, sharing their operation objects.
    # Match that history and database without retaining connections or models.
    return (
        id(connection.settings_dict),
        connection.settings_dict["NAME"],
        migration.app_label,
        migration.name,
        tuple(map(id, migration.operations)),
    )


def standard_methods(migration, restore):
    return (
        type(migration).unapply is Migration.unapply
        and type(migration).apply is restore
        and "apply" not in vars(migration)
        and "unapply" not in vars(migration)
    )


def _groups(executor, plan, full_plan, scope, restore):
    """Use the executor's graph order, not the caller's target order."""
    pending = {m for m, _ in plan}
    ordered = [pair for pair in full_plan if pair[0] in pending]
    if len(ordered) != len(pending):
        return []

    def eligible(pair):
        migration, backwards = pair
        return (
            not backwards
            and standard_methods(migration, restore)
            and restore_key(executor.connection, migration) in scope.restores
            and bool(scalar_tables(migration))
        )

    return [(match, list(group)) for match, group in groupby(ordered, eligible)]


class _Batch:
    """Only defer the full registry render between confirmed scalar restores."""

    def __init__(self, state, planner):
        self.state = state
        self.graph = planner([(key, edges(model)) for key, model in state.models.items()])
        self.migration = None
        self.used = False
        self.last = False

    def apply(self, original, editor):
        # Recheck after apply_start. A listener, a new router, or changed
        # operation must see Django's complete state instead.
        state = self.state
        if not private_registry_allowed(editor.connection, state):
            return False
        selected = scalar_selection(state, self.migration, self.graph)
        if selected is None:
            return False
        local = projection(state, selected)
        original(self.migration, local, editor, collect_sql=False)
        state.models.update(local.models)
        state._relations = None
        state.is_delayed = local.is_delayed
        # Any observer, including apply_success, can request a complete
        # registry. Rejoin eagerly inside the last migration's transaction.
        vars(state).pop("apps", None)
        if self.last:
            _ = state.apps
        self.used = True
        return True


def current_batch(migration, state):
    batch = _current.get()
    if batch is not None and batch.state is state and batch.migration is migration:
        return batch
    return None


def _run(executor, state, group, scope, forwards):
    batch = _Batch(state, scope.planner)
    token = _current.set(batch)
    try:
        for index, (migration, _) in enumerate(group):
            batch.migration = migration
            batch.used = False
            batch.last = index == len(group) - 1
            if index == 0:
                # Django owns the initial render and progress callbacks.
                state = forwards(executor, state, group[:1], group[:1], False, False)
            else:
                state = executor.apply_migration(state, migration)
            if not batch.used:
                # The graph may now be stale. Delegate only unexecuted steps.
                _ = state.apps
                rest = group[index + 1 :]
                return forwards(executor, state, rest, rest, False, False)
            scope.stats.schema_restores += 1
        scope.stats.restore_batches += 1
        return state
    finally:
        _current.reset(token)


def reapply(executor, state, plan, full_plan, fake, fake_initial, *, scope, forwards, restore):
    if scope is not None and scope.restores and isinstance(plan, (list, tuple)):
        if fake or fake_initial:
            for migration, _ in plan:
                scope.restores.discard(restore_key(executor.connection, migration))
        elif (
            len(scope.restores) > 1
            and len(plan) > 1
            and executor.connection.vendor == "postgresql"
            and type(executor) is MigrationExecutor
            and "apply_migration" not in vars(executor)
            and type(state) is ProjectState
            and isinstance(full_plan, (list, tuple))
        ):
            groups = _groups(executor, plan, full_plan, scope, restore)
            if any(match and len(group) > 1 for match, group in groups):
                for match, group in groups:
                    if (
                        match
                        and len(group) > 1
                        and private_registry_allowed(executor.connection, state)
                    ):
                        state = _run(executor, state, group, scope, forwards)
                    else:
                        state = forwards(executor, state, group, group, fake, fake_initial)
                return state
    return forwards(executor, state, plan, full_plan, fake, fake_initial)
