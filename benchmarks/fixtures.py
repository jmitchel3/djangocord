"""Compare repeated ORM setup with explicit class data on a fresh SQLite test DB."""

import argparse
import json
import statistics
import tempfile
import unittest
from pathlib import Path
from time import perf_counter

import django
from django.conf import settings

settings.configure(
    DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
    INSTALLED_APPS=["django.contrib.contenttypes"],
    SECRET_KEY="isolated-benchmark",
    USE_TZ=True,
)
django.setup()

from django.contrib.contenttypes.models import ContentType  # noqa: E402
from django.test import TestCase  # noqa: E402
from django.test.runner import DiscoverRunner  # noqa: E402

from djangocord._native import compare  # noqa: E402
from djangocord.test import FastTestCase, ProfileRunner  # noqa: E402


def suite(shared, cases, rows):
    def create(_):
        return [
            ContentType.objects.create(app_label="sample", model=f"row{i}") for i in range(rows)
        ]

    def check(self):
        # A save in one test must affect neither the next test's copy nor its query.
        self.assertEqual(self.items[0].model, "row0")
        self.assertEqual(ContentType.objects.get(pk=self.items[0].pk).model, "row0")
        self.items[0].model = "changed"
        self.items[0].save()

    class Records(FastTestCase if shared else TestCase):
        if shared:
            shared_data = {"items": create}
        else:

            def setUp(self):
                self.items = create(type(self))

    for index in range(cases):
        setattr(Records, f"test_item_{index:06d}", check)
    return unittest.defaultTestLoader.loadTestsFromTestCase(Records)


def run(mode, args, path=None):
    runner = ProfileRunner(verbosity=0, cord_report=path) if path else DiscoverRunner(verbosity=0)
    tests = suite(mode == "shared", args.tests, args.rows)
    before = perf_counter()
    result = runner.run_suite(tests)
    elapsed = perf_counter() - before
    if not result.wasSuccessful() or result.skipped or result.testsRun != args.tests:
        raise RuntimeError("Incomplete fixture benchmark")
    return elapsed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rows", type=int, default=32)
    parser.add_argument("--tests", type=int, default=100)
    parser.add_argument("--rounds", type=int, default=6)
    args = parser.parse_args()
    if min(args.rows, args.rounds, args.tests) < 1:
        parser.error("use positive counts")

    setup = DiscoverRunner(verbosity=0, interactive=False)
    databases = setup.setup_databases()
    try:
        samples = {"stock": [], "shared": []}
        with tempfile.TemporaryDirectory() as tmp:
            profiles = []
            for mode in samples:
                path = Path(tmp) / (mode + ".json")
                run(mode, args, path)
                raw = path.read_text(encoding="utf-8")
                writes = args.tests + args.rows * (args.tests if mode == "stock" else 1)
                if json.loads(raw)["totals"]["writes"] != writes:
                    raise RuntimeError("Unexpected write count")
                profiles.append(raw)
            print("Profiled separately", compare(*profiles))
        for i in range(args.rounds):
            for mode in list(samples) if i % 2 == 0 else reversed(samples):
                samples[mode].append(run(mode, args))
        for mode, values in samples.items():
            print(mode, "median", round(statistics.median(values), 6), "seconds")
    finally:
        setup.teardown_databases(databases)


if __name__ == "__main__":
    main()
