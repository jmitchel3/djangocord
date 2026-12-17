"""Opt-in historical model rendering for Django migration round trips."""

from __future__ import annotations

import os
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps
from threading import RLock

import django
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.migration import Migration
from django.db.migrations.state import ModelState, ProjectState, StateApps

from ._batches import current_batch, restore_key
from ._batches import reapply as reapply_plan
from ._eligibility import (
    _supported,
    data_only,
    deletes_related_model,
    observer_steps,
    replay_interval,
    sqlite_extra_renders,
    standard_methods,
    supported_prefix,
)
from ._forward import apply_creates, forward_plan
from ._leaves import LeafState, leaf_parent, restore_children
from ._planner import PythonPlanner, ScratchState, edges
from ._schema import (
    can_defer_schema,
    private_registry_allowed,
    projection,
    registry_fallback,
    restore_state,
    scalar_selection,
    scalar_tables,
    schema_state,
)
from ._stats import Stats, count_renders, measure
from ._stream import current_forward, stream_forward


class _Scope:
    def __init__(self, stats):
        self.stats = stats
        self.planner = _planner(stats.backend)
        self.restores = set()


def _start_plan(scope, executor, plan, full_plan, fake, advance, restore):
    if fake:
        return scope.stats._fallback("fake")
    if executor.connection.vendor not in ("sqlite", "postgresql"):
        return scope.stats._fallback("unsupported_database")
    if type(executor) is not MigrationExecutor:
        return scope.stats._fallback("custom_executor")
    if not isinstance(full_plan, (list, tuple)) or not isinstance(plan, (list, tuple)):
        return scope.stats._fallback("unknown_plan")
    steps = replay_interval(executor, plan, full_plan)
    if not steps:
        return scope.stats._fallback("unknown_plan")
    for step in steps:
        if type(step).mutate_state is not advance or "mutate_state" in vars(step):
            return scope.stats._fallback("custom_mutation")
        if not _supported(step.operations):
            return scope.stats._fallback("unsupported_operation")
    if all(data_only(op) for step in steps for op in step.operations):
        return scope.stats._fallback("data_only")
    return _Plan(scope, executor, plan, restore, steps)


@dataclass
class _Snapshot:
    """Decisions for one independently owned pre-migration state."""

    migration: Migration
    selection: tuple | None = None
    deferred: bool = False
    completed: tuple | None = None


class _Plan:
    def __init__(self, scope, executor, plan, restore, steps):
        self.scope = scope
        self.stats = scope.stats
        self.connection = executor.connection
        self.restore = restore
        self.targets = {m for m, _ in plan}
        self.steps = steps
        self.last_unapplied = plan[-1][0]
        self.eager, self.ordered = observer_steps(executor, plan, steps, restore)
        self.saved = {}
        self.previous = None
        self.graph = None
        self.current = None

    def project(self, original, snapshot, state):
        """Validate a step in isolation, before the executor issues any DDL."""
        migration = snapshot.migration
        if not standard_methods(migration, self.restore):
            return None
        if self.connection.vendor == "postgresql":
            if not private_registry_allowed(self.connection, state):
                return None
            selected = scalar_selection(state, migration, self.graph)
            if selected is None:
                if (
                    migration != self.last_unapplied
                    and migration not in self.eager
                    and can_defer_schema(migration, state, self.graph)
                ):
                    self.stats._eligible("deferred_snapshots")
                    snapshot.deferred = True
                return None
            self.stats._eligible("projected_snapshots")
            target = projection(state, selected)
            original(migration, target, preserve=False)
            # Scalars leave the graph intact. The pre-operation snapshot is
            # rendered separately on unapply, never cloned from this registry.
            snapshot.selection = restore_key(self.connection, migration), selected
        else:
            parent = leaf_parent(self.connection, migration, state)
            if parent is None:
                return None
            self.stats._eligible("projected_snapshots")
            local = LeafState(state, parent)
            original(migration, local, preserve=False)
            target = ProjectState(models=local.models, real_apps=local.real_apps)
            target.apps = local.apps
            target.is_delayed = local.is_delayed
            for key in local.models:
                if key != parent:
                    self.graph.update(key, [parent])
                    self.stats.reloads += 1
                    self.stats.models_selected += 1
        self.stats.projected_snapshots += 1
        return target

    def reversal(self, snapshot, state):
        migration = snapshot.migration
        key = restore_key(self.connection, migration)
        parent = leaf_parent(self.connection, migration, state)
        if parent is not None:
            return LeafState(state, parent), "leaf_reversals", key
        prepared, selected = snapshot.selection or (None, None)
        if (
            prepared == key
            and private_registry_allowed(self.connection, state)
            and (tables := scalar_tables(migration))
            and tables.issubset(selected)
        ):
            return projection(state, selected), "schema_reversals", key
        # Recheck the saved definitions. The working graph has moved on.
        part = schema_state(
            self.connection,
            migration,
            state,
            self.scope.planner,
            allow_lazy=snapshot.deferred,
        )
        if part is None:
            return None, None, None
        restorable = len(migration.operations) > 1 or scalar_tables(migration)
        return part[0], "schema_reversals", key if restorable else None

    def fallback(self, reason, original, migration, state, preserve):
        # Earlier snapshots are still valid. Let Django handle this step and
        # everything that follows without repeating any state or database work.
        self.stats._fallback(reason, partial=bool(self.saved))
        self.targets.clear()
        self.current = None
        _ = state.apps
        return original(migration, state, preserve=preserve)

    def advance(self, original, migration, state, preserve):
        if self.previous is not None:
            # Only the executor's transient working copy is narrow. Complete
            # its definitions before it becomes a saved state or is replayed
            # by a retained migration. Its own registry is now lazy.
            state.models = {
                key: model.clone() for key, model in self.previous.items()
            } | state.models
            del state.apps
            self.previous = None
        reason = registry_fallback(state)
        if reason:
            return self.fallback(reason, original, migration, state, preserve)
        if not self.saved:
            if not supported_prefix(state):
                return self.fallback("unsupported_model", original, migration, state, preserve)
            if deletes_related_model(state, self.steps):
                return self.fallback("deleted_relation", original, migration, state, preserve)
            if self.connection.vendor == "sqlite" and sqlite_extra_renders(
                state, self.steps, self.targets
            ):
                return self.fallback("snapshot_cost", original, migration, state, preserve)
            if (
                self.connection.vendor == "postgresql"
                and len(self.targets) > 1
                and all(scalar_tables(step) for step in self.targets)
                and not any(edges(model) for model in state.models.values())
            ):
                # With no relations at all, Django already reloads one class
                # per scalar edit. Isolating/rejoining a run costs more.
                return self.fallback("disconnected", original, migration, state, preserve)
            self.stats.plans += 1
        if preserve:
            self.stats.snapshots += 1
            self.targets.remove(migration)
            snapshot = _Snapshot(migration)
            self.saved[id(state)] = snapshot
        if migration in self.ordered:
            if preserve:
                self.stats.ordered_snapshots += 1
            self.current = original(migration, state, preserve=preserve)
            return self.current
        if self.graph is None:
            self.graph = self.scope.planner(
                [(key, edges(model)) for key, model in state.models.items()]
            )
        if preserve:
            target = self.project(original, snapshot, state)
            if target is not None:
                if migration == self.last_unapplied or migration in self.eager:
                    _ = state.apps
                else:
                    # A prior scratch reload may share classes with its own
                    # registry. Any observer of this snapshot gets fresh ones.
                    vars(state).pop("apps", None)
                if self.targets:
                    self.previous = state.models
                self.current = target
                return target
            _ = state.apps
            target = state.clone()
            # A clone shares model classes and related fields. Detach the
            # snapshot before the scratch reload. For a local PostgreSQL
            # operation only an observer may need its full registry. Still
            # run the normal scratch validation here, before any DDL.
            if snapshot.deferred:
                del state.apps
                self.stats.deferred_snapshots += 1
            elif migration in self.eager:
                target.apps = StateApps(target.real_apps, target.models)
                self.stats.full_snapshots += 1
            else:
                state.apps = StateApps(state.real_apps, state.models)
                self.stats.full_snapshots += 1
            self.current = target
        else:
            target = state
        scratch = ScratchState(target, self.graph, self.stats)
        original(migration, scratch, preserve=False)
        scratch.transfer(target)
        return target


def _planner(backend):
    if backend == "python":
        return PythonPlanner
    if backend != "rust":
        raise ValueError("backend must be 'rust' or 'python'")
    from djangocord._native import Planner

    return Planner


_active = ContextVar("djangocord_migrate_scope", default=None)
_plan = ContextVar("djangocord_migrate_plan", default=None)
_lock = RLock()
_global = None
_scopes = 0
_profilers = 0
_originals = {}


def _patch(profile):
    if profile and (ModelState, "render") not in _originals:
        original = ModelState.render
        ModelState.render = count_renders(original)
        _originals[ModelState, "render"] = original, ModelState.render
    if (Migration, "apply") in _originals:
        return
    backwards = MigrationExecutor._migrate_all_backwards
    forwards = MigrationExecutor._migrate_all_forwards
    mutate = Migration.mutate_state
    unapply = MigrationExecutor.unapply_migration
    apply = Migration.apply
    undo = Migration.unapply

    @wraps(forwards)
    def reapply(self, state, plan, full_plan, fake, fake_initial):
        scope = _active.get() or _global
        with measure(scope, "forward"), forward_plan(scope, self, plan, fake, fake_initial):
            result = stream_forward(
                scope, self, state, plan, full_plan, fake, fake_initial, forwards, restore
            )
            if result is not None:
                return result
            return reapply_plan(
                self,
                state,
                plan,
                full_plan,
                fake,
                fake_initial,
                scope=scope,
                forwards=forwards,
                restore=restore,
            )

    @wraps(backwards)
    def prepare(self, plan, full_plan, fake):
        scope = _active.get() or _global
        with measure(scope, "prepare"):
            session = None
            if scope is not None:
                session = _start_plan(scope, self, plan, full_plan, fake, advance, restore)
            token = _plan.set(session)
            try:
                return backwards(self, plan, full_plan, fake)
            finally:
                _plan.reset(token)

    @wraps(mutate)
    def advance(self, project_state, preserve=True):
        session = _plan.get()
        if (
            session is not None
            and session.targets
            and type(project_state) is ProjectState
            and "apps" in project_state.__dict__
            and (
                (preserve and self in session.targets)
                or (not preserve and project_state is session.current)
            )
        ):
            return session.advance(mutate, self, project_state, preserve)
        return mutate(self, project_state, preserve=preserve)

    @wraps(unapply)
    def reverse(self, state, migration, fake=False):
        with measure(_active.get() or _global, "reverse"):
            result = unapply(self, state, migration, fake=fake)
            session = _plan.get()
            # Only authorize a restore after the transaction, migration record
            # and final progress callback have all succeeded.
            snapshot = session.saved.get(id(state)) if session else None
            if snapshot is None or snapshot.migration is not migration:
                return result
            del session.saved[id(state)]
            if snapshot.completed is None:
                return result
            path, key = snapshot.completed
            if path == "leaf_reversals":
                session.stats.leaf_reversals += 1
            else:
                session.stats.schema_reversals += 1
            if key is not None:
                session.scope.restores.add(key)
            return result

    @wraps(undo)
    def reverse_operations(self, project_state, schema_editor, collect_sql=False):
        # Django has now sent unapply_start. A receiver installed by that
        # callback must see the same model preparations as in stock Django.
        session = _plan.get()
        snapshot = session.saved.get(id(project_state)) if session else None
        if (
            snapshot is None
            or collect_sql
            or snapshot.migration is not self
            or schema_editor.connection.settings_dict is not session.connection.settings_dict
            or not standard_methods(self, restore)
        ):
            return undo(self, project_state, schema_editor, collect_sql=collect_sql)
        local, path, key = session.reversal(snapshot, project_state)
        if local is None:
            _ = project_state.apps
            return undo(self, project_state, schema_editor)
        session.stats._eligible(path)
        undo(self, local, schema_editor)
        snapshot.completed = path, key
        return project_state

    @wraps(apply)
    def restore(self, project_state, schema_editor, collect_sql=False):
        scope = _active.get() or _global
        if scope is not None and scope.restores and not collect_sql:
            key = restore_key(schema_editor.connection, self)
            batch = current_batch(self, project_state)
            if batch is not None:
                if key in scope.restores:
                    scope.restores.remove(key)
                    if batch.apply(apply, schema_editor):
                        return project_state
                _ = project_state.apps
                return apply(self, project_state, schema_editor, collect_sql=False)
            if key in scope.restores:
                scope.restores.remove(key)
                parent = leaf_parent(schema_editor.connection, self, project_state)
                if parent is not None:
                    scope.stats._eligible("leaf_restores")
                    restore_children(project_state, parent, self, schema_editor, apply)
                    scope.stats.leaf_restores += 1
                    return project_state
                if len(self.operations) < 2:
                    return apply(self, project_state, schema_editor, collect_sql=False)
                part = schema_state(schema_editor.connection, self, project_state, scope.planner)
                if part is not None:
                    local, tables = part
                    scope.stats._eligible("schema_restores")
                    apply(self, local, schema_editor, collect_sql=False)
                    restore_state(project_state, local, tables)
                    scope.stats.schema_restores += 1
                    return project_state
        if not collect_sql and apply_creates(
            scope, apply, restore, self, project_state, schema_editor
        ):
            return project_state
        if not collect_sql and (run := current_forward(self, project_state)) is not None:
            return run.apply(apply, schema_editor)
        return apply(self, project_state, schema_editor, collect_sql=collect_sql)

    _originals[MigrationExecutor, "unapply_migration"] = unapply, reverse
    _originals[MigrationExecutor, "_migrate_all_forwards"] = forwards, reapply
    _originals[Migration, "unapply"] = undo, reverse_operations
    _originals[Migration, "apply"] = apply, restore
    _originals[MigrationExecutor, "_migrate_all_backwards"] = backwards, prepare
    _originals[Migration, "mutate_state"] = mutate, advance
    for (owner, name), (_, replacement) in _originals.items():
        setattr(owner, name, replacement)


def _restore_if_idle():
    for (owner, name), (original, replacement) in list(_originals.items()):
        if owner is ModelState:
            if _profilers or (_global is not None and _global.stats.profile):
                continue
        elif _global is not None or _scopes:
            continue
        if getattr(owner, name) is replacement:
            setattr(owner, name, original)
        del _originals[owner, name]


def _new_stats(backend, profile, forward):
    if (
        os.getenv("DJANGOCORD_MIGRATE_DISABLE") == "1"
        or os.getenv("DJANGO_FAST_MIGRATE_DISABLE") == "1"
    ):
        return Stats("disabled")
    if django.VERSION[:2] not in {(5, 2), (6, 0), (6, 1)}:
        raise RuntimeError("djangocord.migrate requires Django 5.2, 6.0 or 6.1")
    if not isinstance(profile, bool):
        raise TypeError("profile must be a boolean")
    if not isinstance(forward, bool):
        raise TypeError("forward must be a boolean")
    _planner(backend)
    return Stats(backend, profile=profile, forward=forward)


def installed():
    """Whether this context or the process opted in."""
    return _active.get() is not None or _global is not None


def install(*, backend="rust", profile=False, forward=False):
    """Opt in for this entire test process. Repeated calls are idempotent."""
    global _global
    with _lock:
        if _global is not None:
            if _global.stats.backend != backend:
                raise RuntimeError("Uninstall the current backend before switching")
            if _global.stats.profile != profile:
                raise RuntimeError("Uninstall before changing profiling")
            if _global.stats.forward != forward:
                raise RuntimeError("Uninstall before changing forward acceleration")
            return _global.stats
        stats = _new_stats(backend, profile, forward)
        if stats.backend != "disabled":
            _patch(profile)
            _global = _Scope(stats)
        return stats


def uninstall():
    """End process-wide acceleration without disturbing open contexts."""
    global _global
    with _lock:
        _global = None
        _restore_if_idle()


@contextmanager
def accelerated(*, backend="rust", profile=False, forward=False):
    """Opt in for one block, with automatic restoration even after a failure."""
    global _scopes, _profilers
    stats = _new_stats(backend, profile, forward)
    if stats.backend == "disabled":
        yield stats
        return
    with _lock:
        _patch(profile)
        _scopes += 1
        _profilers += int(profile)
    token = _active.set(_Scope(stats))
    try:
        yield stats
    finally:
        _active.reset(token)
        with _lock:
            _scopes -= 1
            _profilers -= int(profile)
            _restore_if_idle()
