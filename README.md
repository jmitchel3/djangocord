# DjangoCord

Rust-powered tools for measuring Django tests and accelerating historical migration tests.
This early release supports CPython 3.10+ and ships a native extension. Source builds require Rust.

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
