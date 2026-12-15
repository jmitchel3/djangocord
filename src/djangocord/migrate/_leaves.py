"""SQLite CreateModel runs whose children only point to an existing parent."""

from django.db import migrations, models
from django.db.migrations.state import ProjectState
from django.db.migrations.utils import resolve_relation

from ._planner import edges
from ._schema import plain_model, private_registry_allowed, standard_operation


def leaf_parent(connection, migration, state):
    if (
        connection.vendor != "sqlite"
        or len(migration.operations) < 2
        or not private_registry_allowed(connection, state)
    ):
        return None
    parent = None
    children = set()
    for op in migration.operations:
        if (
            type(op) is not migrations.CreateModel
            or not standard_operation(op)
            or op.bases != (models.Model,)
            or op.options
            or op.managers
        ):
            return None
        key = migration.app_label, op.name_lower
        if key in state.models or key in children:
            return None
        if "apps" in vars(state) and op.name_lower in state.apps.all_models.get(key[0], {}):
            # Includes auto-created through models without a ModelState.
            return None
        children.add(key)
        relations = []
        for _, field in op.fields:
            if (
                not type(field).__module__.startswith("django.db.models.")
                or field.generated
                or field.has_default()
                or field.has_db_default()
            ):
                return None
            if field.is_relation:
                relations.append(field)
        if len(relations) != 1 or type(relations[0]) is not models.ForeignKey:
            return None
        fk = relations[0]
        relation = fk.remote_field
        if (
            not isinstance(relation.model, str)
            or relation.field_name is not None
            or relation.related_name
            or relation.related_query_name
            or relation.parent_link
        ):
            return None
        target = resolve_relation(relation.model, *key)
        if parent is None:
            parent = target
        if target != parent or parent not in state.models:
            return None
    model = state.models[parent]
    if (
        not plain_model(model)
        or model.managers
        or any(field.is_relation for field in model.fields.values())
        or any(children.intersection(edges(existing)) for existing in state.models.values())
    ):
        return None
    return parent


class LeafState(ProjectState):
    """Private to Django's built-in CreateModel state and database methods.

    Each operation needs its own child and its existing FK target. Earlier
    siblings are never read by CreateModel's before/after snapshots. Rebuild
    the parent on clone so registering a child can't change a saved registry.
    """

    def __init__(self, state, parent, *, complete=False):
        keys = state.models if complete else (parent,)
        super().__init__(
            models={key: state.models[key].clone() for key in keys}, real_apps=state.real_apps
        )
        self.parent = parent
        self.is_delayed = state.is_delayed

    def clone(self):
        return LeafState(self, self.parent)

    def add_model(self, model_state):
        registry = self.apps
        self.models[model_state.app_label, model_state.name_lower] = model_state
        registry.render_multiple([model_state])


def restore_children(state, parent, migration, editor, apply):
    """Build an isolated, complete registry once, then register new children."""
    local = LeafState(state, parent, complete=True)
    apply(migration, local, editor, collect_sql=False)
    state.models = local.models
    state.apps = local.apps
    state.is_delayed = local.is_delayed
    state._relations = None
