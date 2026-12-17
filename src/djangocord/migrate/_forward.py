"""Fresh test database acceleration for independently renderable CreateModel runs."""

import sys
from contextlib import contextmanager
from contextvars import ContextVar

from django.db import migrations, models
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.state import ProjectState

from djangocord._native import create_cost

from ._eligibility import standard_methods
from ._planner import edges, field_edges
from ._schema import plain_model, private_registry_allowed, standard_operation

_current = ContextVar("djangocord_creates", default=None)

_CONTRIB_MANAGERS = {
    ("auth", "user"): ("django.contrib.auth.models", "UserManager"),
    ("auth", "group"): ("django.contrib.auth.models", "GroupManager"),
    ("auth", "permission"): ("django.contrib.auth.models", "PermissionManager"),
    ("contenttypes", "contenttype"): ("django.contrib.contenttypes.models", "ContentTypeManager"),
}


def _known_managers(key, managers):
    if not managers:
        return True
    if key not in _CONTRIB_MANAGERS or len(managers) != 1:
        return False
    # Only the historical managers shipped with these migrations. Don't load
    # optional contrib apps or trust subclasses that could observe registration.
    module, cls = _CONTRIB_MANAGERS[key]
    name, manager = managers[0]
    return name == "objects" and type(manager) is getattr(sys.modules.get(module), cls, None)


@contextmanager
def forward_plan(scope, executor, plan, fake, fake_initial):
    # A direct Migration.apply(), fake run or nested executor must not borrow
    # eligibility from an outer plan. Revalidate the operations at apply_start.
    active = None
    if (
        scope is not None
        and scope.stats.forward
        and not fake
        and not fake_initial
        and type(executor) is MigrationExecutor
        and "apply_migration" not in vars(executor)
        and isinstance(plan, (list, tuple))
        and executor.connection.vendor in ("postgresql", "sqlite")
    ):
        active = scope, executor.connection, {id(step) for step, backwards in plan if not backwards}
    token = _current.set(active)
    try:
        yield
    finally:
        _current.reset(token)


def _plain_field(field):
    if (
        not type(field).__module__.startswith("django.db.models.")
        or field.generated
        or field.has_db_default()
        or (field.has_default() and callable(field.default))
        or getattr(field, "swappable_setting", None)
    ):
        return False
    if not field.is_relation:
        return True
    return (
        type(field) in (models.ForeignKey, models.OneToOneField)
        and isinstance(field.remote_field.model, str)
        and not field.remote_field.parent_link
        and field.remote_field.field_name is None
    )


def _worthwhile(migration, state):
    # Unknown fields, custom managers and inheritance can observe or alter
    # registration. An unresolved edge must keep Django's lazy resolution.
    creates = []
    for op in migration.operations:
        if (
            type(op) is not migrations.CreateModel
            or not standard_operation(op)
            or op.bases != (models.Model,)
            or op.managers
            or op.options.keys() - {"db_table", "ordering", "verbose_name", "verbose_name_plural"}
            or not all(_plain_field(f) for _, f in op.fields)
        ):
            return False
        key = migration.app_label, op.name_lower
        if key[1] in state.apps.all_models.get(key[0], {}):
            return False
        creates.append((key, field_edges(*key, (f for _, f in op.fields))))
    if not any(refs for _, refs in creates):
        return False
    existing = []
    for key, model in state.models.items():
        if not plain_model(model) or not _known_managers(key, model.managers):
            return False
        existing.append((key, edges(model)))
    cost = create_cost(existing, creates)
    # The isolated registry renders existing classes once. Demand a margin
    # before paying that cost for a short or mostly disconnected migration.
    return cost is not None and cost > len(existing) + 2


class _CreateState(ProjectState):
    """Private registry for a certified, topologically ordered set of new tables."""

    def clone(self):
        # Built-in CreateModel reads only to_state. Keep a lazy, independent
        # mapping of the previous definitions. No existing definition changes.
        old = ProjectState(self.models.copy(), self.real_apps)
        old.is_delayed = self.is_delayed
        return old

    def add_model(self, model_state):
        self.models[model_state.app_label, model_state.name_lower] = model_state
        self.apps.render_multiple([model_state])


def apply_creates(scope, original, restore, migration, state, editor):
    active = _current.get()
    if active is None or active[0] is not scope or id(migration) not in active[2]:
        return False
    active[2].discard(id(migration))
    connection = active[1]
    if (
        len(migration.operations) < 3
        or type(migration.operations[0]) is not migrations.CreateModel
        or editor.connection.settings_dict is not connection.settings_dict
        or type(editor) is not connection.SchemaEditorClass
        or not standard_methods(migration, restore)
        or "apps" not in vars(state)
        or not private_registry_allowed(connection, state)
        or not _worthwhile(migration, state)
    ):
        return False
    stats = scope.stats
    stats._eligible("forward_creates")
    local = _CreateState({k: m.clone() for k, m in state.models.items()}, state.real_apps)
    local.is_delayed = state.is_delayed
    # Render once before applying anything. Render each following model once.
    # No retry after DDL. Django owns database operations and their transactions.
    _ = local.apps
    original(migration, local, editor, collect_sql=False)
    state.models = local.models
    state.apps = local.apps
    state._relations = None
    state.is_delayed = local.is_delayed
    stats.forward_creates += 1
    stats.created_models += len(migration.operations)
    return True
