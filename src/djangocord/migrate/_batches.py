"""Scoped PostgreSQL reapplication of consecutive scalar changes."""

from contextvars import ContextVar
from itertools import groupby

from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.state import ProjectState

from ._eligibility import observer_steps, standard_methods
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


def _groups(executor, ordered, scope, restore):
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

    def __init__(self, state, scope):
        self.state = state
        self.stats = scope.stats
        self.graph = scope.planner([(key, edges(model)) for key, model in state.models.items()])
        self.migration = None
        self.used = False
        self.last = False
        self.observed = False

    def apply(self, original, editor):
        # Recheck after apply_start. A listener, a new router, or changed
        # operation must see Django's complete state instead.
        state = self.state
        if not private_registry_allowed(editor.connection, state):
            return False
        selected = scalar_selection(state, self.migration, self.graph)
        if selected is None:
            return False
        self.stats._eligible("schema_restores")
        local = projection(state, selected)
        original(self.migration, local, editor, collect_sql=False)
        state.models.update(local.models)
        state._relations = None
        state.is_delayed = local.is_delayed
        # Rejoin before a progress callback can register a class_prepared
        # receiver for the next step, and inside the last transaction.
        if self.observed:
            # Preserve Django's model registration order for late listeners.
            # Scalar additions don't change the set of related models.
            for op in self.migration.operations:
                state.reload_model(self.migration.app_label, op.model_name_lower, delay=True)
        else:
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


def _run(executor, state, group, scope, forwards, ordered):
    scope.stats._eligible("restore_batches")
    batch = _Batch(state, scope)
    token = _current.set(batch)
    try:
        for index, (migration, _) in enumerate(group):
            batch.migration = migration
            batch.used = False
            batch.last = index == len(group) - 1
            batch.observed = migration in ordered
            if index == 0:
                # Django owns the initial render and progress callbacks.
                state = forwards(executor, state, group[:1], group[:1], False, False)
            else:
                state = executor.apply_migration(state, migration)
            if not batch.used:
                # The graph may now be stale. Delegate only unexecuted steps.
                _ = state.apps
                rest = group[index + 1 :]
                _discard(scope, executor, rest, ordered)
                return forwards(executor, state, rest, rest, False, False)
            scope.stats.schema_restores += 1
        scope.stats.restore_batches += 1
        return state
    finally:
        _current.reset(token)


def _discard(scope, executor, group, ordered):
    for migration, _ in group:
        if migration in ordered:
            scope.restores.discard(restore_key(executor.connection, migration))


def reapply(executor, state, plan, full_plan, fake, fake_initial, *, scope, forwards, restore):
    if scope is None or not scope.restores or not isinstance(plan, (list, tuple)):
        return forwards(executor, state, plan, full_plan, fake, fake_initial)
    if fake or fake_initial:
        for migration, _ in plan:
            scope.restores.discard(restore_key(executor.connection, migration))
        return forwards(executor, state, plan, full_plan, fake, fake_initial)
    if len(plan) < 2 or not isinstance(full_plan, (list, tuple)):
        return forwards(executor, state, plan, full_plan, fake, fake_initial)

    # Django runs these migrations in graph order, regardless of target order.
    pending = {m for m, _ in plan}
    sequence = [pair for pair in full_plan if pair[0] in pending]
    if len(sequence) != len(pending):
        return forwards(executor, state, plan, full_plan, fake, fake_initial)
    _, ordered = observer_steps(executor, sequence, [m for m, _ in sequence], restore)
    if (
        len(scope.restores) > 1
        and executor.connection.vendor == "postgresql"
        and type(executor) is MigrationExecutor
        and "apply_migration" not in vars(executor)
        and type(state) is ProjectState
    ):
        groups = _groups(executor, sequence, scope, restore)
        if any(match and len(group) > 1 for match, group in groups):
            for match, group in groups:
                if (
                    match
                    and len(group) > 1
                    and private_registry_allowed(executor.connection, state)
                ):
                    state = _run(executor, state, group, scope, forwards, ordered)
                else:
                    _discard(scope, executor, group, ordered)
                    state = forwards(executor, state, group, group, fake, fake_initial)
            return state
    # Standalone schema and child restores rebuild registries in definition
    # order. Let Django execute the prefix when a listener could see the change.
    _discard(scope, executor, sequence, ordered)
    return forwards(executor, state, plan, full_plan, fake, fake_initial)
