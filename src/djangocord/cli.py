"""Inspect local logs and compare test runs without importing Django."""

import argparse
import sys
from pathlib import Path

from . import __version__
from ._native import compare, rank, render


def main():
    if sys.argv[1:2] == ["test"]:
        from ._launcher import run_test

        return run_test(sys.argv[2:])
    parser = argparse.ArgumentParser(prog="djangocord")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser(
        "test", help="Run the project test suite with DjangoCord and the configured runner."
    )
    timings = commands.add_parser("timings", help="Rank test classes in a --durations log.")
    timings.add_argument("log", type=Path, nargs="?")
    report = commands.add_parser("report", help="Show setup candidates from a saved profile.")
    report.add_argument("profile", type=Path)
    report.add_argument("--limit", type=int, default=10)
    diff = commands.add_parser("compare", help="Check test coverage and compare two profiles.")
    diff.add_argument("before", type=Path)
    diff.add_argument("after", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "report":
            if args.limit < 1:
                parser.error("--limit must be positive")
            print(render(args.profile.read_text(encoding="utf-8"), args.limit), end="")
        elif args.command == "compare":
            print(
                compare(
                    args.before.read_text(encoding="utf-8"), args.after.read_text(encoding="utf-8")
                )
            )
        else:
            rows = rank(args.log.read_text(encoding="utf-8") if args.log else sys.stdin.read())
            if not rows:
                parser.error(
                    "No durations found. Capture both stdout and stderr with --durations=0."
                )
            for name, count, seconds in rows:
                print(f"{seconds:10.3f}s  {count:5d}  {name}")
    except (OSError, ValueError, OverflowError) as error:
        parser.error(str(error))
