"""Private table projections for built-in forward schema operations.

A migration's original schema editor, deferred SQL and transaction stay in
Django. A complete ProjectState remains available at every observable boundary.
"""

from contextvars import ContextVar
from itertools import islice

from django.core.management.commands.migrate import Command
from django.db import migrations as m
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.state import (
    ProjectState,
    StateApps,
    get_related_models_recursive,
    get_related_models_tuples,
)

from ._eligibility import _model_supported, standard_methods
from ._planner import edges, field_edges
from ._schema import (
    _builtin,
    _local_options,
    _requirements,
    private_registry_allowed,
    standard_operation,
)

_active = ContextVar("djangocord_forward_stream", default=None)
_LOOKAHEAD = 12


def _standard_progress(executor):
    progress = executor.progress_callback
    return progress is None or (
        type(getattr(progress, "__self__", None)) is Command
        and getattr(progress, "__func__", None) is Command.migration_progress_callback
    )


def _ordinary(field):
    if _builtin(field):
        return True
    # A non-relational subclass may customize forms or validation without
    # changing migration rendering or SQL. Reject every other override.
    if field.is_relation:
        return False
    allowed = {
        "validate",
        "formfield",
        "__module__",
        "__doc__",
        "__firstlineno__",
        "__static_attributes__",
    }
    for cls in type(field).__mro__:
        if cls.__module__.startswith("django.db.models."):
            return True
        if vars(cls).keys() - allowed:
            return False
    return False


def _simple(model):
    return (
        _model_supported(model.bases, model.options)
        and _local_options(model.options)
        and all(type(manager).__module__.startswith("django.") for _, manager in model.managers)
        and all(_ordinary(field) for field in model.fields.values())
    )


def _safe_column(field):
    return (
        _ordinary(field)
        and not field.many_to_many
        and not field.generated
        and not field.primary_key
        and not field.unique
    )


def _tables(step, op, state):
    """Return the changed key and the old and new outgoing dependency roots."""
    app = step.app_label
    if not standard_operation(op):
        return None
    if type(op) in (m.AlterField, m.RemoveField):
        key = app, op.model_name_lower
        model = state.models.get(key)
        if not model or op.name not in model.fields or not _safe_column(model.fields[op.name]):
            return None
        extra = []
        if type(op) is m.AlterField:
            if not _safe_column(op.field):
                return None
            extra = field_edges(*key, [op.field])
        return key, [key, *extra]
    if type(op) is m.CreateModel:
        key = app, op.name_lower
        if (
            key in state.models
            or not _model_supported(op.bases, op.options)
            or op.managers
            or not _local_options(op.options)
            or not all(_ordinary(field) for _, field in op.fields)
        ):
            return None
        targets = field_edges(*key, (f for _, f in op.fields))
        return key, [target for target in targets if target != key]
    if type(op) is m.AddField:
        key = app, op.model_name_lower
        if not _ordinary(op.field) or op.field.many_to_many or op.field.generated:
            return None
        if key not in state.models or op.name in state.models[key].fields:
            return None
        return key, [key, *field_edges(*key, [op.field])]
    if type(op) in (m.AlterUniqueTogether, m.AlterModelOptions):
        key = app, op.name_lower
        return key, [key]
    required = _requirements(step)
    if not required:
        return None
    tables, created, additional = required
    key = next(iter(tables))
    if created and key in state.models:
        return None
    return key, list((tables | additional) - created)


class _Registry:
    """A disposable working registry that is never shared with a callback."""

    def __init__(self, state, planner):
        self.graph = planner([(k, edges(model)) for k, model in state.models.items()])
        self.apps = StateApps(state.real_apps, {})
        self.present = set()

    def ensure(self, models):
        missing = models.keys() - self.present
        if missing:
            self.apps.render_multiple([models[k] for k in sorted(missing)])
            self.present.update(missing)

    def revise(self, key, models, obsolete):
        dirty = self.graph.revise(key, edges(models[key]), obsolete)
        with self.apps.bulk_update():
            for label, name in self.present.intersection(dirty):
                model = self.apps.all_models[label][name]
                for field in model._meta.local_many_to_many:
                    through = field.remote_field.through
                    if hasattr(through, "_meta") and through._meta.auto_created:
                        self.apps.unregister_model(
                            through._meta.app_label, through._meta.model_name
                        )
                self.apps.unregister_model(label, name)
                self.present.remove((label, name))
        self.ensure(models)


class _TableState(ProjectState):
    """Render the changed table and any dependencies invalidated by the graph."""

    def __init__(self, state, keys, registry, step):
        super().__init__({k: state.models[k].clone() for k in keys}, state.real_apps)
        self.registry = registry
        registry.ensure(self.models)
        self.apps = registry.apps
        self.obsolete = []
        op = step.operations[0]
        if type(op) in (m.RemoveField, m.AlterField):
            key = step.app_label, op.model_name_lower
            self.obsolete = field_edges(*key, [self.models[key].fields[op.name]])

    def reload_model(self, app_label, model_name, delay=False):
        self.registry.revise((app_label, model_name), self.models, self.obsolete)


class _Forward:
    def __init__(self, scope, executor, state, restore):
        self.scope = scope
        self.executor = executor
        self.restore = restore
        self.state = state
        self.registry = None
        self.deferred = False
        self.migration = None
        self.following = []

    def full(self):
        if self.deferred:
            _ = self.state.apps
            self.deferred = False
            self.scope.stats.forward_joins += 1
        self.registry = None

    def selection(self, step):
        operation = step.operations[0]
        info = _tables(step, operation, self.state)
        if not info:
            return None
        if type(operation) in (m.AddField, m.AlterField):
            # SQLite may rebuild referencing tables for key changes. Let Django
            # also run callable defaults with the complete registry available.
            field = operation.field
            if field.primary_key or (field.has_default() and callable(field.default)):
                return None
        key, roots = info
        if self.registry is None:
            self.registry = _Registry(self.state, self.scope.planner)
        keys = self.registry.graph.dependencies(roots)
        if keys is None or len(keys) >= len(self.state.models):
            return None
        if not all(_simple(self.state.models[k]) for k in keys):
            return None
        return key, roots, keys

    def candidates(self, index):
        # Only inspect built-in operations. Never execute state_forwards to
        # predict a later definition or look through a custom migration.
        for operation in self.migration.operations[index : index + _LOOKAHEAD]:
            yield self.migration, operation
        for migration, _ in self.following:
            if not standard_methods(migration, self.restore) or not migration.operations:
                break
            for operation in migration.operations:
                yield migration, operation

    def worthwhile(self, index):
        """Charge for a full registry before starting a run of local edits."""
        if "apps" not in vars(self.state):
            return False
        budget = len(self.state.models) + 2
        projected = set()
        # Bound planning even for a long run of disconnected tables.
        for migration, operation in islice(self.candidates(index), _LOOKAHEAD):
            step = m.Migration(migration.name, migration.app_label)
            step.operations = [operation]
            selection = self.selection(step)
            if selection is None:
                break
            key, roots, keys = selection
            relational = (
                type(operation) is m.CreateModel
                or (type(operation) in (m.AddField, m.AlterField) and operation.field.is_relation)
                or (
                    type(operation) is m.RemoveField
                    and self.state.models[key].fields[operation.name].is_relation
                )
            )
            related = get_related_models_recursive if relational else get_related_models_tuples
            # Like Django, include neighbours of the table's outgoing references
            # even for a delayed, non-relational reload.
            seeds = set(roots)
            if not relational:
                seeds.update(edges(self.state.models[key]))
            affected = seeds.copy()
            for root in seeds:
                model = self.state.apps.all_models.get(root[0], {}).get(root[1])
                if model is None:
                    return False
                affected.update(related(model))
            # Adjacent operations share their dependencies. Pay once for
            # each new class and once per change to the target table.
            budget += len(set(keys) - projected) + 1
            projected.update(keys)
            budget -= len(affected.intersection(self.state.models))
            if budget < 0:
                return True
        return False

    def project(self, step, index):
        if not self.deferred and not self.worthwhile(index):
            return None
        selection = self.selection(step)
        if selection is None:
            return None
        key, _, keys = selection
        return key, _TableState(self.state, keys, self.registry, step)

    def apply(self, original, editor):
        migration = self.migration
        if (
            not migration.operations
            or type(editor) is not self.executor.connection.SchemaEditorClass
        ):
            self.full()
            return original(migration, self.state, editor)
        # Use Django's own apply loop for one operation at a time. This keeps
        # operation.atomic, migration.atomic and deferred SQL in the same editor.
        step = m.Migration(migration.name, migration.app_label)
        step.atomic = migration.atomic
        for index, operation in enumerate(migration.operations):
            step.operations = [operation]
            selection = None
            if len(self.state.models) >= 8 and private_registry_allowed(
                self.executor.connection, self.state
            ):
                selection = self.project(step, index)
            if selection is None:
                self.full()
                original(step, self.state, editor)
                continue
            key, local = selection
            self.scope.stats._eligible("forward_operations")
            original(step, local, editor)
            _ = local.apps
            model = local.models[key]
            self.state.models[key] = model
            self.state._relations = None
            self.state.is_delayed = False
            vars(self.state).pop("apps", None)
            self.deferred = True
            self.scope.stats.forward_operations += 1
        if not self.following:
            self.full()
        return self.state


def current_forward(migration, state):
    run = _active.get()
    if run is not None and run.state is state and run.migration is migration:
        return run
    return None


def stream_forward(scope, executor, state, plan, full_plan, fake, fake_initial, forwards, restore):
    if (
        scope is None
        or not scope.stats.forward
        or scope.restores
        or fake
        or fake_initial
        or type(executor) is not MigrationExecutor
        or type(state) is not ProjectState
        or executor.connection.vendor not in ("postgresql", "sqlite")
        or "apply_migration" in vars(executor)
        or not _standard_progress(executor)
        or not isinstance(plan, (list, tuple))
        or not isinstance(full_plan, (list, tuple))
        or not plan
    ):
        return None
    pending = {m for m, _ in plan}
    sequence = [pair for pair in full_plan if pair[0] in pending]
    if len(sequence) != len(pending) or not private_registry_allowed(executor.connection, state):
        return None
    run = _Forward(scope, executor, state, restore)
    token = _active.set(run)
    try:
        for index, pair in enumerate(sequence):
            migration = pair[0]
            run.following = sequence[index + 1 : index + _LOOKAHEAD]
            if not standard_methods(migration, restore) or not _standard_progress(executor):
                run.full()
                run.migration = None
            else:
                run.migration = migration
            if run.deferred:
                # apps is intentionally lazy between private projections.
                # Suppress an extra render_start event between adjacent steps.
                state = executor.apply_migration(state, migration)
            else:
                state = forwards(executor, state, [pair], [pair], False, False)
            run.state = state
            run.migration = None
        run.full()
        return state
    finally:
        _active.reset(token)
