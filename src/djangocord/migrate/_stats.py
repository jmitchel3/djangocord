"""Per-scope decisions and opt-in measurements of Django executor work."""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import wraps
from time import perf_counter

_PHASES = ("prepare", "reverse", "forward")
_current = ContextVar("djangocord_migrate_phase", default=None)


@dataclass
class Stats:
    """Aggregate counts for one acceleration scope, with optional phase profiling."""

    backend: str
    plans: int = 0
    fallbacks: int = 0
    snapshots: int = 0
    reloads: int = 0
    models_selected: int = 0
    schema_reversals: int = 0
    schema_restores: int = 0
    projected_snapshots: int = 0
    restore_batches: int = 0
    leaf_reversals: int = 0
    leaf_restores: int = 0
    partial_fallbacks: int = 0
    fallback_reasons: dict[str, int] = field(default_factory=dict)
    full_snapshots: int = 0
    ordered_snapshots: int = 0
    deferred_snapshots: int = 0
    eligible: dict[str, int] = field(default_factory=dict)
    forward_operations: int = 0
    forward_joins: int = 0
    forward_creates: int = 0
    created_models: int = 0
    forward: bool = False
    profile: bool = False
    phase_renders: dict[str, int] = field(default_factory=lambda: dict.fromkeys(_PHASES, 0))
    phase_seconds: dict[str, float] = field(default_factory=lambda: dict.fromkeys(_PHASES, 0.0))

    @property
    def renders(self):
        """ModelState.render calls observed inside profiled executor phases."""
        return sum(self.phase_renders.values())

    def _eligible(self, path):
        self.eligible[path] = self.eligible.get(path, 0) + 1

    def _fallback(self, reason, *, partial=False):
        if partial:
            self.partial_fallbacks += 1
        else:
            self.fallbacks += 1
        self.fallback_reasons[reason] = self.fallback_reasons.get(reason, 0) + 1


@dataclass
class _Phase:
    stats: Stats
    name: str
    start: float

    def pause(self, now):
        self.stats.phase_seconds[self.name] += now - self.start


def count_renders(original):
    @wraps(original)
    def render(self, apps):
        current = _current.get()
        if current is not None:
            current.stats.phase_renders[current.name] += 1
        return original(self, apps)

    return render


def measure(scope, name):
    stats = scope.stats if scope is not None and scope.stats.profile else None
    parent = _current.get()
    if stats is None and parent is None:
        return nullcontext()
    return _measure(stats, name, parent)


@contextmanager
def _measure(stats, name, parent):
    # Track exclusive time. Backwards preparation encloses the individual
    # reversals, and a callback can enter another executor or an unprofiled scope.
    start = perf_counter()
    if parent is not None:
        parent.pause(start)
    current = _Phase(stats, name, start) if stats is not None else None
    token = _current.set(current)
    try:
        yield
    finally:
        end = perf_counter()
        _current.reset(token)
        if current is not None:
            current.pause(end)
        if parent is not None:
            parent.start = end
