"""Isolated Django states for operations with a known set of dependencies."""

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
        and not class_prepared.has_listeners()
        and type(state) is ProjectState
        and not _has_unmigrated_models(state)
        and ("apps" not in vars(state) or not state.apps._pending_operations)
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


def schema_state(connection, migration, state, planner):
    """Keep partial registries private to one call of Django's apply/unapply."""
    if (
        connection.vendor != "postgresql"
        or not private_registry_allowed(connection, state)
        or "apps" not in vars(state)
        or not migration.operations
    ):
        return None
    required = _requirements(migration)
    if required is None:
        return None
    tables, created, dependencies = required
    if created.intersection(state.models):
        return None
    roots = (tables | dependencies) - created
    graph = planner([(key, edges(model)) for key, model in state.models.items()])
    selected = graph.dependencies(list(roots))
    if selected is None or len(selected) >= len(state.models):
        return None
    if not all(plain_model(state.models[key]) for key in selected):
        return None
    return projection(state, selected), tables


def restore_state(state, local, tables):
    """Rejoin changed definitions only. Never expose a reduced app registry."""
    for key, model in local.models.items():
        if key in tables:
            state.models[key] = model
    state._relations = None
    state.is_delayed = local.is_delayed
    state.apps = StateApps(state.real_apps, state.models)
