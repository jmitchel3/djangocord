# DjangoCord

DjangoCord speeds up Django CI by doing less repeated work. Its Rust extension
plans historical model reloads, measures SQL during test setup and uses past
timings to balance parallel workers. Django still runs your migrations and
tests. You can adopt each feature separately.

[PyPI](https://pypi.org/project/djangocord/) · [CI guide](https://github.com/jmitchel3/djangocord/blob/main/docs/tests.md) · [Migrations](https://github.com/jmitchel3/djangocord/blob/main/docs/migrations.md) · [Benchmarks](https://github.com/jmitchel3/djangocord/blob/main/docs/benchmarks.md)

## Run your suite

From the directory containing `manage.py`, keep your existing worker count.
This example uses two workers.

```sh
python -m pip install 'djangocord[test]'
djangocord test --parallel=2 --noinput
```

The first complete, successful parallel run saves class timings to
`.djangocord/django-history.json`. Restore that JSON file on the next CI run.
DjangoCord moves expensive classes earlier when the estimated finish time
improves. It keeps test classes intact, honors Django's test-type groups and
leaves `--shuffle` and `--reverse` in control. A missing history starts a new
one. Old entries never select or exclude tests.

```sh
djangocord test --manage backend/manage.py billing.tests --parallel=2
djangocord test --parallel=2 --no-cord-history --cord-report=.djangocord/before.json
djangocord report .djangocord/before.json --limit 10
```

The CLI wraps your configured `DiscoverRunner` subclass and expects Django's
standard parallel suite. You can also run `python manage.py test
--testrunner=djangocord.test.FastRunner` for a project using the default runner.
No service, extra CI machine or persistent test database is required.

## Choose what to install

| Install | Use it for |
| --- | --- |
| `djangocord` | Rank a test duration log with `djangocord timings tests.log`, read reports and compare runs. No Django dependency. |
| `djangocord[migrate]` | Accelerate eligible migration tests and fresh test databases. Includes the planner from django-fast-migrate. |
| `djangocord[test]` | Run Django tests with timing history, optional SQL profiling, explicit shared fixtures and optional migration acceleration. |
| `djangocord[pytest]` | Profile pytest-django fixtures and schedule pytest-xdist groups. |
| `djangocord[all]` | Install all integrations. |

One native distribution contains the Rust engine and Python integrations.
Extras select dependencies. Importing DjangoCord changes no test runner,
settings or migration methods. Use CPython 3.10+ with a compatible Django
5.2, 6.0 or 6.1 release. Releases include Linux x86-64 and ARM64 wheels and a Windows x86-64 wheel.
macOS wheels can follow separately. Version 0.0.3 includes both Intel and
Apple Silicon wheels. A source build requires Rust. Keep your project's
database driver installed.

## Cut repeated test setup

`--cord-report` separates Django discovery, database setup, system checks,
test execution and teardown. It highlights repeated writes in Django `TestCase.setUp` and
function-scoped pytest fixtures. Review what can move to `setUpTestData`.
For factories, `FastTestCase` supplies a small wrapper around Django's
class-level setup and per-test copies.

```python
from djangocord.test import FastTestCase
from .models import Author, Book


class BookTests(FastTestCase):
    shared_data = {
        "author": lambda cls: Author.objects.create(name="Jess"),
        "book": lambda cls: Book.objects.create(author=cls.author, title="Rivers"),
    }

    def test_author(self):
        self.assertEqual(self.book.author, self.author)
```

Keep per-test side effects, clients and mocks in `setUp`. Matching SQL
patterns can have different inputs. DjangoCord never moves a fixture for you.
Repeat the same command after the change and check coverage.

```sh
djangocord test --parallel=2 --no-cord-history --cord-report=.djangocord/after.json
djangocord compare .djangocord/before.json .djangocord/after.json
```

Comparison requires successful, complete, nonempty runs with matching test IDs,
skips and expected failures. Inspect the assertions too. Confirm wall time
with profiling off. Reports contain test IDs including pytest parameter IDs.
Keep them private. They exclude raw SQL and bound parameters.

## Accelerate migrations

For disposable test databases only, add `--cord-migrate` to `djangocord test`.
This opts into rollback planning and fresh migration acceleration on SQLite
and PostgreSQL. Django still executes the SQL, transactions and data callbacks.
Unsupported operations use Django's normal state handling. Combine this flag
with `--cord-report` to see how many model operations were accelerated
during database setup. Keep a stock Django run when validating your project.

Already using `django-fast-migrate`? Replace the dependency with
`djangocord[migrate]` and update the import. Wrap both directions in one scope.

```python
from djangocord.migrate import accelerated

with accelerated() as stats:
    run_migration_test()  # Your existing rollback and restoration.
print(stats.plans, stats.reloads)
```

Use `accelerated(forward=True)` to include fresh migrations. The
[migration guide](https://github.com/jmitchel3/djangocord/blob/main/docs/migrations.md)
covers fallbacks, limitations and profiling. Avoid activating two migration
planners together.

## Use pytest

Load the plugin explicitly. Start with the same worker count and grouping
as your existing xdist job. History-based scheduling supports `loadfile` and
`loadscope` on pytest-xdist 3.8 and 3.9. Other versions keep xdist's order.

```sh
python -m pip install 'djangocord[pytest]'
python -m pytest -p djangocord.pytest -n 2 --dist=loadfile --cord-history=.djangocord/pytest-file.json
python -m pytest -p djangocord.pytest --cord-report=.djangocord/pytest.json
```

## Where it helps

### Fresh databases with real migration histories

Forward acceleration cut migration time for Wagtail and django-allauth
by 34% on SQLite and 31% on PostgreSQL. The django-oscar history alone
took 1–2% longer despite 74 fewer model renders.
These [local benchmarks](https://github.com/jmitchel3/djangocord/blob/main/docs/benchmarks.md#real-migration-histories)
use DjangoCord 0.0.5 and Django 5.2.20. Times are medians of three rounds
and cover only the migration call.

| Applications | Database | Django | DjangoCord | Model renders, Django → DjangoCord |
| --- | --- | ---: | ---: | ---: |
| Wagtail + django-allauth | PostgreSQL 17 | 3.789 s | 2.630 s | 7,618 → 4,719 |
| django-oscar | PostgreSQL 17 | 5.391 s | 5.450 s | 10,757 → 10,683 |
| All three | PostgreSQL 17 | 15.392 s | 12.068 s | 29,119 → 22,814 |
| Wagtail + django-allauth | SQLite | 3.167 s | 2.084 s | 7,588 → 4,740 |
| django-oscar | SQLite | 4.671 s | 4.761 s | 10,756 → 10,682 |
| All three | SQLite | 12.073 s | 9.188 s | 29,152 → 22,869 |

Schemas, table row counts, ordered migration records and model labels matched
Django. Row counts alone cannot verify individual values. Both rollback
examples used Django on both databases. Proxy models and multi-table
inheritance can rule out rollback acceleration.

### Synthetic best cases and a rollback control

The [Linux CI benchmark for 0.0.3](https://github.com/jmitchel3/djangocord/actions/runs/49630076861/job/152848668571)
used the released x86-64 wheel with Django 5.2.20 on Ubuntu 24.04. The
generated migrations put all related tables in one eligible batch.
The fixture example requires moving reusable rows to class setup.

| Workload | Baseline | DjangoCord |
| --- | ---: | ---: |
| Fresh SQLite migration, 80 related tables and one parent | 810 ms | 39 ms |
| Same migration on PostgreSQL 17 | 977 ms | 197 ms |
| 100 SQLite tests, 32 repeated inserts each | 220 ms | 83 ms |
| Uneven two-worker suite with warm timing history | 1.933 s | 1.435 s |
| SQLite rollback and restore of Django's bundled apps | 173 ms | 175 ms |

The largest wins come from repeated rendering or setup. Data migrations,
slow individual queries and already balanced suites can see little benefit
or some overhead. See the [reproduction steps and controls](https://github.com/jmitchel3/djangocord/blob/main/docs/benchmarks.md)
before estimating savings for a whole CI job.

DjangoCord is alpha software. See [changes](https://github.com/jmitchel3/djangocord/blob/main/CHANGELOG.md),
[license](https://github.com/jmitchel3/djangocord/blob/main/LICENSE) and
[attribution](https://github.com/jmitchel3/djangocord/blob/main/NOTICE).
