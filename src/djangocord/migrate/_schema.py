"""Isolated Django states for operations with a known set of dependencies."""

import sys

from django.apps import apps
from django.conf import settings
from django.db import migrations, models
from django.db.migrations.state import ProjectState, StateApps
from django.db.models.signals import class_prepared

from ._planner import edges, field_edges

# These PostgreSQL operations need the named models and their outgoing
# relations, never all incoming references. In particular, don't use this for
# AlterField (can rewrite referencing columns), arbitrary SQL or data callbacks.
_LOCAL = frozenset(
    {
        migrations.CreateModel,
        migrations.AddField,
        migrations.AddIndex,
        migrations.RemoveIndex,
        migrations.AddConstraint,
        migrations.RemoveConstraint,
    }
)


def _builtin(obj):
    return type(obj).__module__.startswith(("django.db.models.", "django.contrib.postgres."))


def _local_options(options):
    return all(
        _builtin(obj) for name in ("indexes", "constraints") for obj in options.get(name, ())
    )


def standard_operation(op):
    return not any(
        method in vars(op)
        for method in (
            "state_forwards",
            "database_forwards",
            "database_backwards",
            "allow_migrate_model",
        )
    )


def plain_model(model):
    return (
        model.bases == (models.Model,)
        and not model.options.get("proxy")
        and _local_options(model.options)
        and all(type(manager).__module__.startswith("django.") for _, manager in model.managers)
        and all(map(_builtin, model.fields.values()))
    )


def _has_unmigrated_models(state):
    # The loader includes apps without models in real_apps. Only model classes
    # contributed by those apps would be absent from our dependency graph.
    if "apps" in vars(state):
        return bool(state.apps.real_models)
    # Match StateApps without forcing a full render between batch steps.
    for label in state.real_apps:
        try:
            config = apps.get_app_config(label)
        except LookupError:
            return True  # Let Django handle an unknown app at its normal render.
        if next(iter(config.get_models()), None) is not None:
            return True
    return False


def _observable_preparations():
    if not class_prepared.has_listeners():
        return False
    # django-simple-history 3.13.0 attaches a receiver per tracked live model.
    # Non-inheriting records return immediately for every other class. A
    # ModelState.render() always constructs a new class, never this live one.
    # Don't import an optional app, disconnect signals or assume future APIs.
    module = sys.modules.get("simple_history.models")
    version = getattr(sys.modules.get("simple_history"), "__version__", None)
    records = getattr(module, "HistoricalRecords", None)
    if version != "3.13.0" or records is None:
        return True
    receivers, asynchronous = class_prepared._live_receivers(None)
    if asynchronous or not receivers:
        return True
    for receiver in receivers:
        instance = getattr(receiver, "__self__", None)
        if (
            type(instance) is not records
            or getattr(receiver, "__func__", None) is not records.finalize
            or getattr(instance, "inherit", None) is not False
            or getattr(getattr(getattr(instance, "cls", None), "_meta", None), "apps", None)
            is not apps
        ):
            return True
    return False


def registry_fallback(state):
    """What would be lost by rendering this state from model definitions?"""
    if _observable_preparations():
        return "class_prepared"
    if "apps" not in vars(state):
        return None
    if state.apps._pending_operations:
        # A later migration may resolve a lazy reference. StateApps validates
        # all references on construction, unlike Django's running registry.
        return "pending_relation"
    # Deleting the final model leaves its AppConfig in Django's registry.
    # An auto-created through model can still be registered under that label.
    labels = state.apps.app_configs.keys() - state.real_apps
    if labels.difference(label for label, _ in state.models):
        return "empty_app"
    return None


def private_registry_allowed(connection, state):
    if connection.vendor == "postgresql":
        from django.db.backends.postgresql.schema import DatabaseSchemaEditor
    elif connection.vendor == "sqlite":
        from django.db.backends.sqlite3.schema import DatabaseSchemaEditor
    else:
        return False
    return (
        connection.SchemaEditorClass is DatabaseSchemaEditor
        and not settings.DATABASE_ROUTERS
        and type(state) is ProjectState
        and registry_fallback(state) is None
        and not _has_unmigrated_models(state)
    )


def scalar_tables(migration):
    """Only additions that leave the dependency graph unchanged."""
    tables = set()
    for op in migration.operations:
        if (
            type(op) is not migrations.AddField
            or not standard_operation(op)
            or not op.preserve_default
            or type(op.field).__module__ != "django.db.models.fields"
            or op.field.is_relation
            or op.field.generated
            or op.field.primary_key
            or not op.field.null
            or op.field.has_default()
            or op.field.has_db_default()
            or getattr(op.field, "auto_now", False)
            or getattr(op.field, "auto_now_add", False)
        ):
            return None
        tables.add((migration.app_label, op.model_name_lower))
    return tables or None


def projection(state, selected):
    """Force a fresh render so Django validates later changes as they happen."""
    local = ProjectState(
        models={k: state.models[k].clone() for k in selected}, real_apps=state.real_apps
    )
    local.apps = StateApps(local.real_apps, local.models)
    local.is_delayed = state.is_delayed
    return local


def scalar_selection(state, migration, graph):
    tables = scalar_tables(migration)
    if not tables:
        return None
    selected = graph.dependencies(list(tables))
    if not selected or len(selected) >= len(state.models):
        return None
    if not all(plain_model(state.models[key]) for key in selected):
        return None
    # Replacing a field could remove an edge from the relation graph.
    seen = set()
    for op in migration.operations:
        key = migration.app_label, op.model_name_lower
        if op.name in state.models[key].fields or (key, op.name) in seen:
            return None
        seen.add((key, op.name))
    return selected


def _requirements(migration):
    """Find every table used by this migration, including newly introduced FKs."""
    tables = set()
    created = set()
    dependencies = set()
    for op in migration.operations:
        if type(op) not in _LOCAL or not standard_operation(op):
            return None
        if isinstance(op, migrations.CreateModel):
            if op.bases != (models.Model,) or op.managers or not _local_options(op.options):
                return None
            name = op.name_lower
            created.add((migration.app_label, name))
            fields = [field for _, field in op.fields]
        else:
            name = op.model_name_lower
            fields = [op.field] if isinstance(op, migrations.AddField) else []
        if not all(map(_builtin, fields)):
            return None
        if isinstance(op, migrations.AddConstraint) and not _builtin(op.constraint):
            return None
        if isinstance(op, migrations.AddIndex) and not _builtin(op.index):
            return None
        tables.add((migration.app_label, name))
        dependencies.update(field_edges(migration.app_label, name, fields))
    return tables, created, dependencies


def _schema_selection(state, required, graph):
    tables, created, dependencies = required
    if created.intersection(state.models):
        return None
    roots = (tables | dependencies) - created
    selected = graph.dependencies(list(roots))
    if selected is None or len(selected) >= len(state.models):
        return None
    if not all(key in state.models and plain_model(state.models[key]) for key in selected):
        return None
    return selected


def can_defer_schema(migration, state, graph):
    """Predict if unapply can use a smaller registry, without rendering it."""
    required = _requirements(migration)
    return bool(required and required[0]) and _schema_selection(state, required, graph) is not None


def schema_state(connection, migration, state, planner, *, allow_lazy=False):
    """Keep partial registries private to one call of Django's apply/unapply."""
    if (
        connection.vendor != "postgresql"
        or not private_registry_allowed(connection, state)
        or (not allow_lazy and "apps" not in vars(state))
        or not migration.operations
    ):
        return None
    required = _requirements(migration)
    if required is None:
        return None
    graph = planner([(key, edges(model)) for key, model in state.models.items()])
    selected = _schema_selection(state, required, graph)
    if selected is None:
        return None
    return projection(state, selected), required[0]


def restore_state(state, local, tables):
    """Rejoin changed definitions only. Never expose a reduced app registry."""
    for key, model in local.models.items():
        if key in tables:
            state.models[key] = model
    state._relations = None
    state.is_delayed = local.is_delayed
    state.apps = StateApps(state.real_apps, state.models)
