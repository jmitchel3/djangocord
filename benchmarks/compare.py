"""Measure graph planning and complete Django round trips separately.

Run from a source checkout with the built wheel installed. Uses synthetic data
and isolated in-memory SQLite databases. With --postgres each trial creates
and drops a new PostgreSQL database using the configured PG* environment.
"""

import argparse
import gc
import statistics
import sys
from contextlib import nullcontext
from pathlib import Path
from time import perf_counter
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
from test_compatibility import database_shape, postgres_trial  # noqa: E402
from test_controls import control  # noqa: E402
from test_migrations import (  # noqa: E402
    ModelState,
    Planner,
    PythonPlanner,
    add,
    f,
    fast,
    m,
    move,
    pk,
    trial,
)
from test_schema import mixed_history  # noqa: E402


def graph(implementation, count, repetitions):
    keys = [("catalog", f"title_{i}") for i in range(count)]
    rows = [(k, keys[i - 1 : i] if i else []) for i, k in enumerate(keys)]
    start = perf_counter()
    index = implementation(rows)
    visits = 0
    for iteration in range(repetitions):
        key, refs = rows[iteration % count]
        visits += len(index.update(key, refs))
    elapsed = perf_counter() - start
    return visits, elapsed


def round_trip(ex, base, latest, backend, profile):
    before = database_shape(ex)
    render = ModelState.render
    renders = 0

    def count_render(model, apps):
        nonlocal renders
        renders += 1
        return render(model, apps)

    gc.collect()
    with (
        patch.object(ModelState, "render", count_render)
        if profile and not backend
        else nullcontext(),
        fast.accelerated(backend=backend, profile=profile) if backend else nullcontext() as stats,
    ):
        start = perf_counter()
        move(ex, base)
        reverse = perf_counter() - start
        middle = database_shape(ex)
        start = perf_counter()
        restored = move(ex, latest)
        forward = perf_counter() - start
    if before != database_shape(ex):
        raise RuntimeError("Reapply changed the schema or migration records")
    label = backend or "stock"
    if profile:
        print(label, "renders", stats.renders if stats else renders)
        if stats:
            print("  renders by phase", stats.phase_renders, "eligible", stats.eligible)
            print("  seconds by phase", {k: round(v, 5) for k, v in stats.phase_seconds.items()})
            print(
                "  full snapshots",
                stats.full_snapshots,
                "ordered",
                stats.ordered_snapshots,
                "projected",
                stats.projected_snapshots,
                "deferred",
                stats.deferred_snapshots,
                "fallbacks",
                stats.fallback_reasons,
            )
    else:
        print(label, "reverse", round(reverse, 5), "restore", round(forward, 5))
    return (middle, before), reverse + forward, stats, restored


def rollback(backend, count, profile=False):
    with trial() as ex:
        add(ex, "catalog", "base", [m.CreateModel("Publisher", [pk()])])
        operations = []
        for i in range(count):
            operations.append(
                m.CreateModel(
                    f"Title{i}", [pk(), ("publisher", f.ForeignKey("catalog.Publisher", f.CASCADE))]
                )
            )
        add(ex, "catalog", "titles", operations, ("catalog", "base"))
        move(ex, [("catalog", "titles")])
        result, elapsed, stats, restored = round_trip(
            ex, [("catalog", "base")], [("catalog", "titles")], backend, profile
        )
        if len(list(restored.apps.get_models())) != count + 1:
            raise RuntimeError("Reapply changed the registry")
        if stats and not stats.reloads:
            raise RuntimeError("Expected the accelerated path")
        return result, elapsed


def sqlite_control(backend, name, count, profile=False):
    with control(name, count) as (ex, base, latest):
        result, elapsed, stats, _ = round_trip(ex, base, latest, backend, profile)
        if stats and stats.fallbacks != 1:
            raise RuntimeError("Expected Django to handle the control")
        return result, elapsed


def scalar_history(ex, count, steps, fields):
    base = [m.CreateModel("Author", [pk()])]
    for i in range(1, count):
        base.append(
            m.CreateModel(
                f"Reader{i}",
                [
                    pk(),
                    ("label", f.TextField(null=True)),
                    ("author", f.ForeignKey("notes.Author", f.CASCADE)),
                ],
            )
        )
    add(ex, "notes", "base", base)
    parent = ("notes", "base")
    for i in range(steps):
        ops = [
            m.AddField("author", f"extra_{i}_{j}", f.IntegerField(null=True)) for j in range(fields)
        ]
        name = f"step_{i:04}"
        add(ex, "notes", name, ops, parent)
        parent = ("notes", name)
    return [parent]


def postgres(backend, count, steps, fields, profile=False):
    with postgres_trial() as ex:
        if steps:
            latest = scalar_history(ex, count, steps, fields)
        else:
            base = [m.CreateModel("Author", [pk()]), m.CreateModel("Note", [pk()])]
            base.extend(
                m.CreateModel(
                    f"Reader{i}", [pk(), ("author", f.ForeignKey("notes.Author", f.CASCADE))]
                )
                for i in range(count)
            )
            add(ex, "notes", "base", base)
            add(
                ex,
                "notes",
                "fields",
                [
                    m.AddField("note", "owner", f.ForeignKey("notes.Author", f.CASCADE, null=True)),
                    m.AddField("note", "body", f.TextField(null=True)),
                    m.AddIndex("note", f.Index(fields=["body"], name="note_body_idx")),
                ],
                ("notes", "base"),
            )
            latest = [("notes", "fields")]
        move(ex, latest)
        result, elapsed, stats, _ = round_trip(ex, [("notes", "base")], latest, backend, profile)
        if stats and not steps and (stats.schema_reversals, stats.schema_restores) != (1, 1):
            raise RuntimeError("Expected a projected reverse and restore")
        if stats and steps > 1 and stats.restore_batches != 1:
            raise RuntimeError("Expected one batch of restored scalar additions")
        return result, elapsed


def postgres_mixed(backend, count, profile=False):
    with postgres_trial() as ex:
        callbacks = []
        latest = mixed_history(ex, count, callbacks)
        move(ex, latest)
        result, elapsed, stats, _ = round_trip(ex, [("notes", "base")], latest, backend, profile)
        if callbacks != [[], [], []]:
            raise RuntimeError("Expected all three historical reads")
        if stats and stats.deferred_snapshots != 2:
            raise RuntimeError("Expected two deferred schema snapshots before the callback")
        return result, elapsed


def compare_migrations(case, args, *params):
    backends = (None, "python", "rust")
    if args.profile:
        # Keep instrumentation out of every timed round.
        values = [case(mode, *params, profile=True)[0] for mode in backends]
        if not all(value == values[0] for value in values):
            raise RuntimeError("Profiling returned different results")
    compare(
        {(mode or "stock"): lambda mode=mode: case(mode, *params) for mode in backends},
        args.rounds,
    )


def compare(cases, rounds):
    samples = {key: [] for key in cases}
    reference = None
    for i in range(rounds):
        for name in list(cases) if i % 2 == 0 else reversed(cases):
            value, elapsed = cases[name]()
            if reference is None:
                reference = value
            if value != reference:
                raise RuntimeError(f"{name} returned a different result")
            samples[name].append(elapsed)
    for label, times in samples.items():
        print(
            label,
            "median",
            f"{statistics.median(times):.6f}s",
            "runs",
            [round(t, 5) for t in times],
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", type=int, default=4)
    parser.add_argument("--models", type=int, default=40)
    parser.add_argument(
        "--profile", action="store_true", help="count renders and time phases in a separate pass"
    )
    parser.add_argument(
        "--controls",
        action="store_true",
        help="include data migrations, Django contrib and mixed PostgreSQL operations with --postgres",
    )
    parser.add_argument("--postgres", action="store_true", help="also test PostgreSQL round trips")
    parser.add_argument("--steps", type=int, default=0, help="PostgreSQL scalar migrations")
    parser.add_argument("--fields", type=int, default=1, help="nullable fields per scalar step")
    args = parser.parse_args()
    if args.rounds < 1 or args.models < 1 or args.steps < 0 or args.fields < 1:
        parser.error("supply positive counts or leave --steps at zero")
    if args.steps and (not args.postgres or args.models < 2):
        parser.error("--steps needs --postgres and at least two models")
    print("djangocord", fast.__version__)
    print("Dependency chain of 400 models, 2,000 updates")
    compare(
        {
            "python": lambda: graph(PythonPlanner, 400, 2000),
            "rust": lambda: graph(Planner, 400, 2000),
        },
        args.rounds,
    )
    print("SQLite reverse and restore with", args.models, "child models")
    compare_migrations(rollback, args, args.models)
    if args.controls:
        print("SQLite 10 data migrations with", args.models, "models")
        compare_migrations(sqlite_control, args, "callbacks", args.models)
        print("SQLite admin, auth, contenttypes and sessions")
        compare_migrations(sqlite_control, args, "contrib", args.models)
    if args.postgres:
        if args.steps:
            print(
                "PostgreSQL",
                args.models,
                "models,",
                args.steps,
                "steps,",
                args.fields,
                "fields per step",
            )
        else:
            print("PostgreSQL reverse and restore with", args.models, "related models")
        compare_migrations(postgres, args, args.models, args.steps, args.fields)
        if args.controls:
            print("PostgreSQL indexes, constraints, foreign keys and a data callback")
            compare_migrations(postgres_mixed, args, args.models)


if __name__ == "__main__":
    main()
