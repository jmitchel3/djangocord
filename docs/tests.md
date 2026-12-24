# Speed up a CI test job

Start with your normal database and worker count. Measure the entire command,
including database setup, at least a few times. Use separate runs for
profiling. A faster setup phase can still leave the job dominated by one slow
test or by starting workers.

## Keep the existing runner

```sh
python -m pip install 'djangocord[test]'
djangocord test --noinput --parallel=2
```

Run from the project directory or pass `--manage path/to/manage.py`. DjangoCord
runs that script with the `test` command, keeps your settings and reads your
configured `TEST_RUNNER`. It wraps subclasses of `DiscoverRunner` that use
Django's standard parallel test suite. Custom discovery, setup hooks and
system checks stay in place. DjangoCord refuses an incompatible runner.
For an explicit `--testrunner`, use `manage.py test` directly.

With Django's default runner, you can set
`TEST_RUNNER = "djangocord.test.FastRunner"` in test settings. For a custom
runner, put the mixin first.

```python
from djangocord.test import FastMixin
from .runner import ProjectRunner


class TimedRunner(FastMixin, ProjectRunner):
    pass
```

Use `ProfileRunner` or `ProfileMixin` for console profiling by default.
Those variants leave scheduling off unless you pass `--cord-history FILE`.
On Python configurations where forkserver is the default and Django 5.2
cannot initialize those workers, the dedicated `djangocord test --parallel`
command selects spawn if the project hasn't chosen a start method.

## Give long classes an earlier start

The first successful parallel run measures each class in a worker.
The Rust scheduler uses only the current discovery list. It scales previous
durations for changes in test count and gives new classes the median cost per
test. It simulates the original queue and a longest-first queue for the same
workers. It reorders within Django's test-type groups only when predicted
time drops by more than 1%. Times are estimates. The scheduler never splits
a class, bypasses discovery, skips tests or creates extra workers.

- Use `--cord-history FILE` to choose where to save class timings. Serial
  Django runs leave parallel history alone.
- Use `--no-cord-history` for stock order without history updates.
  `--reverse` and `--shuffle` keep their requested order.
- Failed or partial runs leave previous timings alone. History smooths
  samples and retires groups after 30 missed updates. An unreadable or
  incompatible file triggers a warning and stays untouched.
- Give separate suites, settings, databases and grouping modes distinct
  files. Ignore `.djangocord/` in version control. Discarding history is safe.

### GitHub Actions

After installing the project and its test dependencies, restore the latest
compatible timing file and save a fresh key for each successful run.
Here the job has two existing workers and uses PostgreSQL. Change the key
prefix when the job's hardware, suite or database changes. Consult
[GitHub's cache key matching rules](https://docs.github.com/en/actions/reference/workflows-and-actions/dependency-caching)
for branch and restore behavior.

```yaml
- name: Restore Django timings
  uses: actions/cache@55cc8345863c7cc4c66a329aec7e433d2d1c52a9 # v6.1.0
  with:
    path: .djangocord/django-history.json
    key: cord-v1-${{ runner.os }}-pg-2-${{ github.run_id }}-${{ github.run_attempt }}
    restore-keys: |
      cord-v1-${{ runner.os }}-pg-2-
- name: Run Django tests
  run: djangocord test --parallel=2 --noinput
```

Other CI systems can restore and save the same JSON file using their normal
cache. History contains class or group names, elapsed times, age and counts.
Cache only the history file. Database snapshots, profiles and secrets do
not belong in this cache.

## Separate database setup from test execution

Run the same test selection twice on equivalent disposable databases.

```sh
djangocord test --no-cord-history --parallel=2 --cord-report=.djangocord/plain.json
djangocord test --no-cord-history --parallel=2 --cord-migrate --cord-report=.djangocord/migrated.json
djangocord compare .djangocord/plain.json .djangocord/migrated.json
```

The Django report times discovery, database setup, system checks, suite
execution and database teardown. The runner total also includes environment
setup and other work between phases. If a run ends with a teardown exception,
the previous report and timing history stay untouched. Use a fresh filename
or check the exit code before reading a report.

With `--cord-migrate`, the report also shows the backend and counts of models
created in batches, projected operations and full registry rebuilds during
database setup. Zero accelerated operations can mean your settings skip
migrations, the schema is already current, or none of the operations qualify.
A high setup time in that case can come from building tables directly,
cloning databases or loading data. Investigate those costs before tuning
the migration planner. Migrations run by test methods are outside these
setup counts.

## Find repeated setup

```sh
djangocord test --no-cord-history --parallel=2 --cord-report=.djangocord/before.json
djangocord report .djangocord/before.json --limit 20
```

The native recorder counts calls on Django connections and measures setup
time. It looks for repeated sequences of SQL templates during successful
instance setup in Django `TestCase` classes or function-scoped pytest fixtures.
It compares query shapes without using the parameter values. It excludes
`TransactionTestCase` from class-sharing suggestions. A repeated shape
is a place to review, even if different tests supply different values.

When the rows really are the same, use Django's `setUpTestData()` or
DjangoCord's `FastTestCase.shared_data`. A factory receives the test class
and can refer to earlier declarations. Return values must support deep
copying. Use unique public names that do not collide with test methods or
attributes. The speedup depends on Django's transactional class fixtures.
Django can run setup for every test on databases without transaction support.

```python
from djangocord.test import FastTestCase
from .factories import create_order, create_team


class OrderTests(FastTestCase):
    shared_data = {
        "team": lambda cls: create_team(),
        "order": lambda cls: create_order(team=cls.team),
    }

    def test_team(self):
        self.assertEqual(self.order.team_id, self.team.pk)
```

Leave clients, sessions, mocks, clocks, external side effects and any setup
that depends on the current test inside per-test hooks. Keep tests requiring
real commits on `TransactionTestCase`. DjangoCord doesn't change transaction
isolation or automatically broaden fixture scope.

```sh
djangocord test --no-cord-history --parallel=2 --cord-report=.djangocord/after.json
djangocord compare .djangocord/before.json .djangocord/after.json
djangocord test --no-cord-history --parallel=2 --reverse
```

`compare` fails for empty, incomplete or unsuccessful runs, or differing
test IDs, skips or expected failures. Matching IDs alone cannot prove the
assertions are equivalent. Read the test changes and rerun the unprofiled
command. Compare medians with the same worker count and database conditions.

Django reports record IDs when tests start, including repeated IDs. A custom
runner can replace tests after discovery. If it bypasses the configured
result class or the worker IDs disagree with Django's replayed events, the
report is marked unsuccessful for comparison. This leaves Django's own exit
status unchanged. Older reports remain readable and use discovery IDs, so
regenerate both sides of a comparison if your runner can change the suite.

## pytest-django and xdist

```sh
python -m pip install 'djangocord[pytest]'
python -m pytest -p djangocord.pytest --cord-report=.djangocord/pytest.json
python -m pytest -p djangocord.pytest -n 2 --dist=loadscope --cord-history=.djangocord/scopes.json
```

The plugin is explicit. Use it with your existing pytest-django settings.
`--cord-migrate` activates the [migration planner](migrations.md) during
the session. `--cord-report` works with serial and distributed runs.
Fixture reporting covers user-defined function-scoped fixtures. Dynamic
nested fixture setup is charged to the outer fixture once. Session, module
and class fixtures can still contribute to total SQL.

The controller waits for pytest to finish before publishing results. A late
failure leaves timing history unchanged. If a finish hook raises, an older
report can still be on disk. Check the command exit status before using it.

The plugin reorders whole files or scopes with pytest-xdist 3.8 and 3.9 in
`loadfile` or `loadscope` mode. It honors `--no-loadscope-reorder`. Other
modes and versions keep xdist's scheduler. A serial run can seed file
timings. Use separate history files for files and scopes.

xdist gives each worker a group, then offers it another when two or fewer
tests remain. When all groups have at most two tests and fit in the first
two assignments per worker, DjangoCord tries pairing large groups with
small ones. For longer queues, it estimates when each worker will ask for
more work. It assumes equal time per test within each group and changes
the order only if the estimated finish time improves by more than 1%.
One slow test can change which worker gets the next group. Compare whole
commands with the same test selection and worker count, with the plugin
off for the baseline.

With pytest 9, DjangoCord counts each parent test once and uses its elapsed
time, which includes its subtests. Skipped subtests are recorded under the
parent ID. A failed subtest
prevents a successful report and a history update.

With `--dist=each`, xdist still schedules the tests. DjangoCord verifies each
worker's collection separately and keeps one copy of each executed ID per
worker. Compare runs with the same repetition counts. An incomplete worker
or a crash prevents the run from updating history.

## What the numbers include

- Django's `elapsed_ns` covers suite execution and worker startup. The
  separate `phase_ns` entries include `runner`, `discovery`, `database_setup`,
  `checks`, `suite` and `database_teardown` when Django invokes these hooks.
  pytest elapsed time covers the
  session from session start until session finish, including collection.
  Compare like with like. Measure the whole command for CI decisions.
- SQL totals include cursor calls observed on Django connections in the
  current thread. Other threads and external processes can escape observation.
  The counter treats each `executemany` as one call. It counts INSERT,
  UPDATE, DELETE, REPLACE and MERGE statements as writes, including those
  after leading comments or in a `WITH` statement. SQL passed as an object,
  such as `psycopg.sql.Composed`, counts as a call but never as a write.
- SQL time includes downstream database wrappers and driver time. Parallel
  work overlaps. Worker observations can sum to more than elapsed wall time.
- Reports include test IDs, class and fixture names, outcomes and aggregate
  counters. They exclude raw SQL and bound parameters. A pytest parameter ID
  can itself contain private data. Keep reports private and use separate
  paths for history and profile JSON.

For a quick look at expensive classes from an existing Django duration log,
use Python 3.12+ with a Django version that supports `--durations`.

```sh
python manage.py test --durations=0 > tests.log 2>&1
djangocord timings tests.log
```

The reader ranks class totals from reported test methods. Shortened logs
include only reported methods. Class-level setup is outside these totals.
