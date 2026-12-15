"""Time a new SQLite or PostgreSQL migration. Data and database creation are isolated."""

import argparse
import gc
import os
import sys
from contextlib import nullcontext
from pathlib import Path
from time import perf_counter
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
from compare import compare  # noqa: E402
from test_compatibility import database_shape, postgres_trial, state_signature  # noqa: E402
from test_forward import BASE, creates  # noqa: E402
from test_migrations import ModelState, add, fast, m, move, pk, trial  # noqa: E402


def measure(factory, count, *, enabled, profile):
    with factory() as ex:
        ops = [m.CreateModel("Writer", [pk()]), *creates(count)]
        add(ex, *BASE, ops)
        render = ModelState.render
        calls = 0

        def count_render(model, apps):
            nonlocal calls
            calls += 1
            return render(model, apps)

        gc.collect()
        with (
            patch.object(ModelState, "render", count_render) if profile else nullcontext(),
            fast.accelerated(forward=True) if enabled else nullcontext() as stats,
        ):
            start = perf_counter()
            state = move(ex, [BASE])
            elapsed = perf_counter() - start
        if enabled and stats.created_models != count + 1:
            raise RuntimeError("Expected all models to use the forward planner")
        if profile:
            print("djangocord" if enabled else "stock", "renders", calls)
        return (database_shape(ex), state_signature(state, True)), elapsed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--models", type=int, nargs="+", default=[20, 40, 80])
    parser.add_argument("--rounds", type=int, default=4)
    parser.add_argument("--postgres", action="store_true")
    args = parser.parse_args()
    if args.rounds < 1 or min(args.models) < 3:
        parser.error("use at least three child tables and one round")
    if args.postgres and os.getenv("DFM_TEST_POSTGRES") != "1":
        parser.error("set DFM_TEST_POSTGRES=1 only for a disposable PostgreSQL instance")
    factory = postgres_trial if args.postgres else trial
    for count in args.models:
        print("PostgreSQL" if args.postgres else "SQLite", count, "children, one parent")

        def run(enabled, profile=False, count=count):
            return measure(factory, count, enabled=enabled, profile=profile)

        if run(False, True)[0] != run(True, True)[0]:
            raise RuntimeError("Different schemas, migration records or model relations")
        compare(
            {"stock": lambda run=run: run(False), "djangocord": lambda run=run: run(True)},
            args.rounds,
        )


if __name__ == "__main__":
    main()
