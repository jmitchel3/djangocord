"""Reproduce an uneven two-worker Django run with real SQLite queries, no sleeps."""

import argparse
import os
import re
import statistics
import subprocess
import sys
import tempfile
from pathlib import Path
from time import perf_counter

import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes"],
        SECRET_KEY="isolated-benchmark",
        USE_TZ=True,
    )
django.setup()

from django.contrib.contenttypes.models import ContentType  # noqa: E402
from django.core.management import execute_from_command_line  # noqa: E402
from django.test import TestCase  # noqa: E402


def group(index):
    class QueryCase(TestCase):
        def test_records(self):
            obj = ContentType.objects.create(app_label="bench", model="item")
            # Eight short classes and one long class at the end of discovery.
            for _ in range(int(os.environ["CORD_QUERIES"]) * (8 if index == 8 else 1)):
                self.assertEqual(ContentType.objects.get(pk=obj.pk), obj)

    QueryCase.__name__ = QueryCase.__qualname__ = f"QueryCase{index}"
    return QueryCase


for i in range(9):
    globals()[f"QueryCase{i}"] = group(i)


def run(history, fast, count):
    labels = [f"schedule.QueryCase{i}" for i in range(9)]
    cmd = [
        sys.executable,
        str(Path(__file__).resolve()),
        "test",
        *labels,
        "--parallel=2",
        "-v2",
        "--noinput",
    ]
    if fast:
        cmd.extend(["--testrunner=djangocord.test.FastRunner", f"--cord-history={history}"])
    start = perf_counter()
    result = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        env={**os.environ, "CORD_QUERIES": str(count)},
        timeout=180,
    )
    duration = perf_counter() - start
    output = result.stderr + result.stdout
    ran = sorted(
        re.findall(r"test_records \((schedule[.]QueryCase\d+)[.]test_records\).*?ok", output)
    )
    if result.returncode or ran != labels:
        raise RuntimeError(output)
    return duration, "DjangoCord scheduled" in output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--queries", type=int, default=1000)
    parser.add_argument("--rounds", type=int, default=4)
    args = parser.parse_args()
    if min(args.queries, args.rounds) < 1:
        parser.error("use positive counts")
    samples = {"stock": [], "history": []}
    with tempfile.TemporaryDirectory() as tmp:
        history = Path(tmp) / "history.json"
        print("cold history", round(run(history, True, args.queries)[0], 3))
        for i in range(args.rounds):
            for key in list(samples) if i % 2 == 0 else reversed(samples):
                seconds, ordered = run(history, key == "history", args.queries)
                print(key, round(seconds, 3), "reordered", ordered)
                samples[key].append(seconds)
    for key, times in samples.items():
        print(key, "median", round(statistics.median(times), 3))


if __name__ == "__main__":
    if sys.argv[1:2] == ["test"]:
        execute_from_command_line()
    else:
        main()
