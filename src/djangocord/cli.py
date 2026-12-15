"""Local analysis of Django test durations."""

import argparse
import sys

from . import __version__
from ._native import rank


def main():
    parser = argparse.ArgumentParser(prog="djangocord")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)
    timings = commands.add_parser("timings", help="Rank test classes in a --durations log.")
    timings.add_argument(
        "log", type=argparse.FileType("r", encoding="utf-8"), nargs="?", default=sys.stdin
    )
    args = parser.parse_args()
    rows = rank(args.log.read())
    if not rows:
        parser.error("No durations found. Capture both stdout and stderr with --durations=0.")
    for name, count, seconds in rows:
        print(f"{seconds:10.3f}s  {count:5d}  {name}")
