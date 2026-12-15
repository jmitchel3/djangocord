# DjangoCord

Rust-powered tools for measuring Django tests and accelerating historical migration tests.
This early release supports CPython 3.10+ and ships a native extension. Source builds require Rust.

## Find repeated fixture work

The development branch adds the following profiling tools. The first release, v0.0.2, includes [log analysis](#find-expensive-test-classes) and [migration acceleration](#accelerate-migration-tests).

After installing the checkout with `python -m pip install '.[test]'`, select the runner on a test command. No application registration or persistent database is required.

```sh
python manage.py test --testrunner=djangocord.test.ProfileRunner --parallel=4 --cord-report=.djangocord/before.json
djangocord report .djangocord/before.json --limit 15
```

The Rust profiler ranks classes by cumulative setup time. It flags repeated SQL templates with writes in Django `TestCase.setUp`. Review the records for differences before sharing them. Parameter values can vary between otherwise identical calls.

Use Django's own `setUpTestData` or declare factories in `FastTestCase`. Factories run in declaration order, so a later record can use an earlier one.

```python
from djangocord.test import FastTestCase
from .models import Author, Book

class BookTests(FastTestCase):
    shared_data = {
        "author": lambda cls: Author.objects.create(name="Ada"),
        "book": lambda cls: Book.objects.create(author=cls.author, title="Rivers"),
    }

    def test_author(self):
        self.assertEqual(self.book.author, self.author)
```

Django handles transactions and per-test deep copies. Use fresh clients, mocks, cache resets, clock changes and side effects in each test. Keep real transaction tests on `TransactionTestCase`. The profiler leaves fixtures alone until you choose to change the test class.

Repeat the same test command with the same workers after the change. Also run it with `--reverse` to find order dependencies.

```sh
python manage.py test --testrunner=djangocord.test.ProfileRunner --parallel=4 --cord-report=.djangocord/after.json
djangocord compare .djangocord/before.json .djangocord/after.json
```

Comparison returns an error for failed, empty or incomplete runs, changed test IDs, different skips or changed expected failures. Matching IDs alone cannot establish equivalent assertions. Use the normal test command as the CI gate and confirm performance without instrumentation on the same runner.

### Existing project runner

Put the mixin first to preserve project discovery, URL preload and test database setup. This integration expects the standard Django parallel suite and remote runner.

```python
from djangocord.test import ProfileMixin
from .runner import ProjectRunner

class MeasuredRunner(ProfileMixin, ProjectRunner):
    pass
```

### Measurement scope

* Execution time covers Django's suite run, including parallel worker startup. It excludes discovery, database creation and teardown. Worker times are cumulative observations per process.
* SQL totals count cursor calls seen on Django connections in each test worker's current thread. Queries from other threads or processes can escape observation. Writes count statements beginning with INSERT, UPDATE, DELETE, REPLACE or MERGE. An executemany call counts once.
* The setup table covers instance setup. Class setup contributes to overall SQL totals. Database time includes the downstream driver call, which can include other database wrappers. Concurrent timings overlap.
* The JSON contains test IDs, class names, outcomes and aggregate counts. It excludes SQL, parameters and fixture values. Keep reports private if test names contain application details.

## Find expensive test classes

Install with `python -m pip install 'djangocord[test]'`. On Python 3.12+ with Django 5.2, capture the test durations and rank classes by their total reported time.

```sh
python manage.py test --durations=0 > tests.log 2>&1
djangocord timings tests.log
```

The output shows cumulative seconds, number of reported methods and class name. Parallel test times overlap. The figures describe the recorded work and exclude class setup. Shortened logs include only reported tests. The standalone log reader also works with a plain `pip install djangocord`.

## Accelerate migration tests

Install with `python -m pip install 'djangocord[migrate]'` for Django 5.2. In a disposable PostgreSQL or SQLite test database, wrap rollback and restore in the same block. Replace the example labels with your test migrations.

```python
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from djangocord.migrate import accelerated

with accelerated() as stats:
    MigrationExecutor(connection).migrate([("books", "0001_initial")])
    MigrationExecutor(connection).migrate([("books", "0002_title")])
print(stats)
```

The Rust planner limits historical model rendering. Django runs the actual schema operations and callbacks. Use the experimental migration accelerator only in isolated, serial migration tests and compare results with stock Django. Its context temporarily patches Django internals process-wide. Importing DjangoCord leaves migrations unchanged.

Use `python -m pip install 'djangocord[migrate,test]'` for both features. The migration code derives from [django-fast-migrate v0.0.4](https://github.com/jmitchel3/django-fast-migrate/tree/v0.0.4). See LICENSE and NOTICE.


## Build and test from source

Use a Rust toolchain, a virtual environment and Python 3.10 or later. The combined extras select Django 5.2. The test extra also supports Django 6.0 on compatible Python versions.

```sh
cargo test --locked
python -m pip install '.[migrate,test]'
python -m unittest discover -s tests -v
```

The default suite uses isolated SQLite databases. The CI workflow also runs the migration checks against a disposable PostgreSQL service with pgvector. Never point those tests at a live application database.
