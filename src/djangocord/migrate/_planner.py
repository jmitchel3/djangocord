"""Reference planner and the adapter from Django state to the native graph."""

from collections import defaultdict

from django.db.migrations.state import ProjectState
from django.db.migrations.utils import resolve_relation


class PythonPlanner:
    """Readable parity oracle for the Rust planner. No rendered classes are cached."""

    def __init__(self, rows):
        self.targets = {}
        self.incoming = defaultdict(set)
        for key, edges in rows:
            self._replace(key, edges)

    def _replace(self, key, edges):
        previous = self.targets.get(key, set())
        current = set(edges)
        for target in previous - current:
            self.incoming[target].discard(key)
        for target in current - previous:
            self.incoming[target].add(key)
        self.targets[key] = current
        return previous ^ current

    def update(self, key, edges, delay=False):
        changed = self._replace(key, edges)
        local = delay and not changed
        pending = [key, *changed]
        if local:
            pending.extend(self.incoming.get(key, ()))
        seen = set()
        while pending:
            model = pending.pop()
            if model not in seen and model in self.targets:
                seen.add(model)
                if not local:
                    pending.extend(self.incoming.get(model, ()))
        return sorted(seen)

    def revise(self, key, edges, obsolete):
        self._replace(key, edges)
        return sorted(
            {
                entry
                for k in [key, *obsolete]
                if k in self.targets
                for entry in self.update(k, self.targets[k])
            }
        )

    def remove(self, key):
        if key in self.targets:
            self._replace(key, [])
            del self.targets[key]

    def dependencies(self, roots):
        pending = list(roots)
        seen = set()
        while pending:
            key = pending.pop()
            if key not in self.targets:
                return None
            if key not in seen:
                seen.add(key)
                pending.extend(self.targets[key])
        return sorted(seen)


def edges(model):
    """Foreign keys, one-to-ones and both ends of explicit through models."""
    return field_edges(model.app_label, model.name_lower, model.fields.values())


def field_edges(app_label, model_name, fields):
    result = []
    for field in fields:
        relation = field.remote_field
        if not field.is_relation or relation is None:
            continue
        for target in (relation.model, getattr(relation, "through", None)):
            if target is not None:
                result.append(resolve_relation(target, app_label, model_name))
    return result


class ScratchState(ProjectState):
    """A private registry for replaying state_forwards during reverse planning."""

    def __init__(self, state, graph, stats):
        super().__init__(models=state.models, real_apps=state.real_apps)
        self.apps = state.apps
        self.is_delayed = state.is_delayed
        self._relations = state._relations
        self.graph = graph
        self.stats = stats

    def _find_reload_model(self, app_label, model_name, delay=False):
        if delay:
            self.is_delayed = True
        key = app_label, model_name
        affected = set(self.graph.update(key, edges(self.models[key]), delay=delay))
        self.stats.reloads += 1
        self.stats.models_selected += len(affected)
        # Automatic through models are not ModelStates. Remove their old
        # registry entries before Django creates the replacement classes.
        for label, name in tuple(affected):
            model = self.apps.all_models.get(label, {}).get(name)
            if model is None:
                continue
            for field in model._meta.local_many_to_many:
                through = field.remote_field.through
                if hasattr(through, "_meta") and through._meta.auto_created:
                    affected.add((through._meta.app_label, through._meta.model_name))
        return affected

    def remove_model(self, app_label, model_name):
        super().remove_model(app_label, model_name)
        self.graph.remove((app_label, model_name))

    def transfer(self, state):
        state.models = self.models
        state.apps = self.apps
        state.is_delayed = self.is_delayed
        state._relations = self._relations
