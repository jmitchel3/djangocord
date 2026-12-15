"""The test CLI is a thin entry point into a project's own manage.py."""

import argparse
import multiprocessing
import runpy
import sys
from pathlib import Path


def _configure_start_method(version, args):
    # Django 5.2 doesn't initialize forkserver workers. Only this dedicated
    # CLI process may choose spawn, and only when no method was already set.
    if (
        version[:2] == (5, 2)
        and any(a == "--parallel" or a.startswith("--parallel=") for a in args)
        and multiprocessing.get_start_method(allow_none=True) is None
        and multiprocessing.get_all_start_methods()[0] == "forkserver"
    ):
        multiprocessing.set_start_method("spawn")


def run_test(argv):
    parser = argparse.ArgumentParser(
        prog="djangocord test",
        add_help=False,
        allow_abbrev=False,
        description="Run your project's manage.py test with DjangoCord scheduling.",
        epilog="Pass Django test labels and options through. Use --help in a project for the full list.",
    )
    parser.add_argument("--manage", default="manage.py", metavar="PATH", help="Path to manage.py.")
    options, args = parser.parse_known_args(argv)
    manage = Path(options.manage).resolve()
    if not manage.is_file():
        if "--help" in args or "-h" in args:
            parser.print_help()
            return
        parser.error("Cannot find manage.py. Run from your project or pass --manage PATH.")
    if any(a == "--testrunner" or a.startswith("--testrunner=") for a in args):
        parser.error(
            "DjangoCord wraps TEST_RUNNER. Use manage.py test to supply a different runner."
        )
    try:
        import django
    except ImportError:
        parser.error("Install djangocord[test] to use this command.")
    _configure_start_method(django.VERSION, args)
    original = sys.argv
    sys.argv = [str(manage), "test", "--testrunner=djangocord.test.auto.Runner", *args]
    sys.path.insert(0, str(manage.parent))
    try:
        runpy.run_path(str(manage), run_name="__main__")
    finally:
        sys.argv = original
        sys.path.remove(str(manage.parent))
