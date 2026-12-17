"""Eligibility checks for Django's rendered rollback interval."""

from django.db import migrations, models
from django.db.migrations.migration import Migration

_ALLOWED = frozenset(
    {
        migrations.CreateModel,
        migrations.DeleteModel,
        migrations.AddField,
        migrations.RemoveField,
        migrations.AlterField,
        migrations.RenameField,
        migrations.RenameModel,
        migrations.AlterModelManagers,
        migrations.AlterModelOptions,
        migrations.AlterUniqueTogether,
        migrations.AddIndex,
        migrations.RemoveIndex,
        migrations.RenameIndex,
        migrations.AddConstraint,
        migrations.RemoveConstraint,
        migrations.RunPython,
        migrations.RunSQL,
        migrations.SeparateDatabaseAndState,
    }
)


def standard_methods(migration, restore):
    return (
        type(migration).unapply is Migration.unapply
        and type(migration).apply is restore
        and "apply" not in vars(migration)
        and "unapply" not in vars(migration)
    )


def _model_supported(bases, options):
    # Method-only mixins don't add parents to the dependency graph. A model
    # reference (including a string base) needs Django's inheritance handling.
    return (
        bool(bases)
        and bases[-1] is models.Model
        and not options.get("proxy")
        and all(
            type(base) is type
            and not issubclass(base, models.Model)
            and not hasattr(base, "_meta")
            and all("__init_subclass__" not in vars(cls) for cls in base.__mro__[:-1])
            for base in bases[:-1]
        )
    )


def _field_supported(field):
    return not field.is_relation or type(field) in (
        models.ForeignKey,
        models.OneToOneField,
        models.ManyToManyField,
    )


def _extension_supported(op):
    # Don't import a PostgreSQL driver or pgvector on a SQLite-only install.
    cls = type(op)
    if cls.__module__ == "django.contrib.postgres.operations":
        from django.contrib.postgres.operations import CreateExtension, TrigramExtension

        known = (CreateExtension, TrigramExtension)
    elif cls.__module__ == "pgvector.django.extensions":
        from django.contrib.postgres.operations import CreateExtension
        from pgvector.django import VectorExtension

        known = (VectorExtension,)
    else:
        return False
    # Only the database methods do work. Django still runs those itself.
    return cls in known and cls.state_forwards is CreateExtension.state_forwards


def _supported(operations):
    for op in operations:
        if type(op) not in _ALLOWED and not _extension_supported(op):
            return False
        if isinstance(op, migrations.CreateModel):
            if not _model_supported(op.bases, op.options):
                return False
            fields = (field for _, field in op.fields)
        elif isinstance(op, (migrations.AddField, migrations.AlterField)):
            fields = (op.field,)
        else:
            fields = ()
        if not all(map(_field_supported, fields)):
            return False
        if not _supported(getattr(op, "state_operations", ())):
            return False
    return True


def replay_interval(executor, plan, full_plan):
    """Mirror the rendered portion of Django's backwards preparation pass."""
    pending = {m for m, _ in plan}
    applied = executor.loader.applied_migrations
    steps = []
    for migration, _ in full_plan:
        if migration in pending:
            pending.remove(migration)
        elif not steps or (migration.app_label, migration.name) not in applied:
            continue
        steps.append(migration)
        if not pending:
            return steps
    return []


def _state_operations(operations):
    for op in operations:
        yield op
        if nested := getattr(op, "state_operations", None):
            yield from _state_operations(nested)


def deletes_related_model(state, steps):
    """A cloned Django registry can retain reverse relations after deletion.

    Rebuilding it from surviving definitions loses those relations. Check the
    entire rendered interval before taking a snapshot, including retained steps.
    """
    changed = set()
    for step in steps:
        app = step.app_label
        for op in _state_operations(step.operations):
            if type(op) is migrations.DeleteModel:
                key = app, op.name_lower
                model = state.models.get(key)
                if (
                    key in changed
                    or model is None
                    or any(field.is_relation for field in model.fields.values())
                ):
                    return True
            # The initial definitions cannot rule out relations for these
            # models. Avoid executing state operations twice to find out.
            elif type(op) is migrations.CreateModel:
                changed.add((app, op.name_lower))
            elif type(op) is migrations.RenameModel:
                changed.add((app, op.new_name_lower))
            elif type(op) in (migrations.AddField, migrations.AlterField) and op.field.is_relation:
                changed.add((app, op.model_name_lower))
    return False


def data_only(op):
    return type(op) is migrations.RunPython or (
        type(op) in (migrations.RunSQL, migrations.SeparateDatabaseAndState)
        and not op.state_operations
    )


def sqlite_extra_renders(state, steps, targets):
    """Only delegate when even an optimistic full-snapshot plan costs more."""
    if len(targets) < 2 or state.apps.real_models:
        return False
    size = len(state.models)
    planner_min = django_max = 0
    for step in steps:
        ops = step.operations
        if step in targets:
            # Independent children may use a much smaller registry.
            if len(ops) > 1 and all(
                type(op) is migrations.CreateModel and not op.options for op in ops
            ):
                return False
            planner_min += size
        for op in ops:
            if data_only(op):
                continue
            if type(op) is migrations.CreateModel:
                size += 1
            elif type(op) not in (
                migrations.AddField,
                migrations.RemoveField,
                migrations.AlterField,
                migrations.AlterModelOptions,
                migrations.AlterUniqueTogether,
            ):
                return False
            # Each of these operations reloads once. Django can visit at
            # most the entire registry. ScratchState visits at least the edit.
            planner_min += 1
            django_max += size
    return planner_min > django_max


def _may_attach_listener(op, backwards):
    if (
        type(op) not in _ALLOWED
        or "database_backwards" in vars(op)
        or "database_forwards" in vars(op)
    ):
        return True
    if type(op) is migrations.RunPython:
        callback = op.reverse_code if backwards else op.code
        return callback is not migrations.RunPython.noop
    if type(op) is migrations.SeparateDatabaseAndState:
        return any(_may_attach_listener(item, backwards) for item in op.database_operations)
    return False


def observer_steps(executor, plan, steps, restore):
    """Keep Django's registration order before an observable model reload."""
    eager = set()
    observable = executor.progress_callback is not None
    for migration, backwards in plan:  # Execution order can differ from preparation order.
        if observable:
            eager.add(migration)
        elif not standard_methods(migration, restore) or any(
            _may_attach_listener(op, backwards) for op in migration.operations
        ):
            observable = True
    # A new StateApps renders models in definition order. Django moves each
    # reloaded model to the end, which can affect subsequent signal order.
    # Let Django prepare the prefix that establishes this ordering.
    for index in range(len(steps) - 1, -1, -1):
        step = steps[index]
        if step in eager and any(
            not data_only(op) or getattr(op, "database_operations", ()) for op in step.operations
        ):
            return eager, set(steps[:index])
    return eager, set()


def supported_prefix(state):
    """Django already replayed the unrendered prefix. Inspect surviving definitions only."""
    return all(
        _model_supported(model.bases, model.options)
        and all(map(_field_supported, model.fields.values()))
        for model in state.models.values()
    )
