# Migration tests

Install `djangocord[migrate]` in the test environment. This includes the Rust
planner and Django integration from django-fast-migrate, with the later
compatibility fixes, phase profiling and opt-in fresh database path. Supported
Django series are 5.2, 6.0 and 6.1 on SQLite and PostgreSQL.

## Switching packages

Replace `django-fast-migrate` in your dependency file with
`djangocord[migrate]`. Update `from django_fast_migrate import accelerated` to
`from djangocord.migrate import accelerated` or replace
`import django_fast_migrate as fast` with `import djangocord.migrate as fast`.
Rebuild the test environment. Do not activate both planners in one process.
DjangoCord doesn't install the old distribution or claim its import name.
The original rollback APIs and `DJANGO_FAST_MIGRATE_DISABLE=1` still work.

## Try a rollback in an isolated test database

Importing the package leaves Django unchanged. Wrap the rollback and reapply
together. This example starts with a fully migrated Django test database.
Substitute your own migration, model and field names.

```python
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase
from djangocord.migrate import accelerated


class TitleMigrationTests(TransactionTestCase):
    def test_title_added(self):
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        with accelerated() as stats:
            old = executor.migrate([("library", "0001_initial")])
            try:
                book = old.apps.get_model("library", "Book")
                self.assertFalse(hasattr(book, "title"))
            finally:
                restored = MigrationExecutor(connection).migrate(latest)
        self.assertTrue(hasattr(restored.apps.get_model("library", "Book"), "title"))
        print(stats)
```

Use a fresh executor to pick up migration records after each transition.
Restoring all leaf nodes also brings back dependent apps. The context manager
restores Django's methods on exit. Your test is responsible for restoring its
database schema. A failed migration can leave earlier steps committed.

Rust is the default. The planner indexes model relations, updates the graph as
migration operations change models, and finds dependent models to reload.
Each saved rollback state has its own registry, rendered on demand when possible. Django retains control
of validation, database operations and migration order.

- Use `accelerated(backend="python")` to compare the rollback graph against its reference implementation. Run without the context for the Django baseline.
- For an entire isolated test process, call `install()` and clean up with `uninstall()`. Set `DJANGOCORD_MIGRATE_DISABLE=1` before activation to disable it.

## Fresh test database creation

In a **disposable test process**, `accelerated(forward=True)` also looks for
migrations consisting entirely of simple, ordered `CreateModel` operations.
Use the context around the call that creates the test database. For the
Django runner, use `--cord-migrate` with DjangoCord's runner.

The Rust planner estimates how many related classes Django would render as
each table is added. It requires dependencies to exist before each operation
and enough repeated work to justify building a separate registry. Django
executes the original migration in its original order and transaction.
DjangoCord builds each new class once and returns a full registry. It never
skips migrations, records synthetic successes, persists a database or
retries failed SQL.

Custom operations, mixed migrations, unresolved relations, model inheritance,
custom fields, routers and model preparation listeners can all turn this path
off. `stats.forward_creates` counts accelerated migrations and
`stats.created_models` counts their tables. First compare with plain Django,
including migration records, callbacks and resulting schema. The graph
cost estimate selects a path, it isn't a timing or a count of SQL queries.

## Understand a run

`stats.plans` counts rollbacks that started using the planner. `stats.fallbacks`
counts rollbacks delegated entirely to Django. A plan that starts accelerated
and later returns preparation to Django also increments `stats.partial_fallbacks`.
The counts in `stats.fallback_reasons` include both kinds of delegation.

| Reason | Why Django takes over |
| --- | --- |
| `empty_app` | A migrated app has lost its final model. Its empty app label can still be visible to callbacks. |
| `pending_relation` | A later step may resolve a reference that a newly built registry would reject immediately. |
| `class_prepared` | A model preparation listener could observe extra model creation. |
| `data_only` | The replay interval has no model changes, such as a series of `RunPython` callbacks. |
| `snapshot_cost` | The SQLite plan would rebuild more models than Django could reload. |
| `disconnected` | Repeated scalar changes on PostgreSQL have no relationships to traverse. |
| `fake`, `unsupported_database`, `custom_executor`, `unknown_plan` | The executor or plan is outside the supported execution paths. |
| `unsupported_operation`, `custom_mutation`, `unsupported_model` | A replayed operation, migration method or inherited model needs Django's state handling. |

For a closer look, pass `profile=True` to `accelerated()` or `install()`.
Repeated calls to `install()` return the same stats object. To change its
options, call `uninstall()` first.

```python
executor = MigrationExecutor(connection)
latest = executor.loader.graph.leaf_nodes()
with accelerated(profile=True) as stats:
    executor.migrate([("library", "0001_initial")])
    MigrationExecutor(connection).migrate(latest)

print(stats.fallback_reasons, stats.eligible)
print(stats.renders, stats.phase_renders, stats.phase_seconds)
```

Profiling counts actual `ModelState.render` calls and measures elapsed seconds
per phase, including delegated work. `prepare` covers the backwards executor outside
individual reversals, `reverse` covers those reversals, and `forward` covers
the forwards executor, including restores. Initial plan construction and
database setup are outside these intervals. The render hook and timers are
off by default. Use a separate run without profiling for timings.

- `snapshots` counts states saved by the planner. `ordered_snapshots` counts those prepared by Django to preserve registration order. `projected_snapshots` counts steps validated with a smaller registry.
- For the remaining steps, `deferred_snapshots` counts full registries built on demand and `full_snapshots` counts full registries rebuilt immediately to isolate validation from the saved state.
- `reloads` and `models_selected` measure dependency selections. A full registry rebuild can render many classes even with zero reloads.
- `schema_reversals`, `schema_restores` and `restore_batches` track PostgreSQL operations and completed restore groups. `leaf_reversals` and `leaf_restores` track SQLite child tables.
- `eligible` counts attempts at these optimizations by counter name. A failed operation or interrupted batch can leave the attempt count higher than the completed count.

## Limits

The planner uses private Django APIs. Use it only in test processes with disposable
databases. Compare results with stock Django on your own migration history before
enabling it in CI. Forward-only migration runs use Django unless you explicitly enable the option below.
The planner supports SQLite and PostgreSQL. It checks the applied steps from
the first through the last rollback snapshot, including any retained steps in
between. Django builds the earlier state. The planner checks its models before
reusing that state and ignores future, unapplied operations.

Rollback preparation supports field and model renames, manager changes,
plain Python mixins before `models.Model` and the database-only
`TrigramExtension` and `VectorExtension` operations. The extension packages
are optional. Django handles fake rollbacks, unknown operations in the
rendered interval, proxy models and multi-table inheritance.
The hooks are process-wide while installed, so keep
other migration runners out of that process.

Apps without migrations can still contribute models to Django's historical
registry. When they do, the planner keeps the full registry for schema operations.
Apps that supply no models, such as `django.contrib.staticfiles`, keep their
app labels and allow the smaller registries described below.

Progress and data callbacks can attach a `class_prepared` receiver partway
through a run. Django prepares the earlier steps that determine model
registration order for these listeners. During a restore with progress
callbacks, the planner also reloads models in Django's order between steps.

## PostgreSQL schema operations

Keep the rollback and reapply calls in the same `accelerated()` block to
exercise both paths. For eligible migrations the planner follows outgoing
references from the tables in use, including explicit through tables. Django
gets an isolated registry containing those models for one migration.

This applies to built-in model creation, field addition, index and constraint
changes. A migration that also contains a data callback, raw SQL, a field
alteration, or an unknown operation keeps the full execution state. Database
routers, model preparation listeners and missing dependencies also turn off
this optimization. Failed database operations propagate without retry.

For a local schema reversal, the planner can leave the full saved registry
unrendered while still validating each operation on the working state before
any database changes. It rechecks dependencies against the saved definitions
at reversal time. An observer requesting the full registry gets an independent
copy. The executor's final rollback state always remains complete.

For simple nullable scalar `AddField` steps without defaults, preparation
also uses only the affected models and their dependencies. Each intermediate
step is validated before rollback starts. If at least two consecutive steps
were reversed successfully in this scope on this database, their reapply
can rebuild the full registry once for the group when there is no progress
callback. This includes single-operation migrations. Django still runs each
migration with its own transaction settings, progress events and records.
Callbacks and returned states see complete models.
Other eligible restores still require multiple operations in one migration.
For repeated scalar changes in a graph without relationships, Django already
reloads one model per change, so the package delegates that plan.

## SQLite child tables

When a migration creates several independent models pointing to the same
existing parent, each child can be rendered without rebuilding all earlier
siblings. The fast path requires ordinary `CreateModel` operations, one
plain foreign key per child, and a parent without outgoing relationships.
Custom fields, explicit reverse names, sibling references, many-to-many
fields, model options, routers or model preparation listeners exclude this
path. For simple multi-step histories the planner compares the minimum work
of rebuilding snapshots with an upper bound on Django's model reloads.
It leaves the plan to Django when even the lower estimate is more expensive.
SQLite table rewrites are unchanged.

## Verify and benchmark

From a checkout with the package installed, run the following.

```sh
cargo test --locked
python -m unittest discover -s tests -v
python benchmarks/compare.py --rounds 4 --models 40 --controls --profile
python benchmarks/fresh.py --rounds 4 --models 20 40 80
```

`compare.py` reports graph updates and a complete SQLite rollback and restore separately.
It checks results before comparing elapsed times. Graph speed alone does not
predict total test time. `--controls` adds ten data migrations and the
migrations bundled with Django's admin, auth, contenttypes and sessions apps.
`--profile` counts renders and reports time by phase in a separate pass
before the timed rounds.

The Linux source-distribution job also runs PostgreSQL parity and failure tests.
For a local run, install `psycopg[binary]` and `pgvector` and set
`DFM_TEST_POSTGRES=1`, `PGHOST`, `PGPORT`, `PGUSER` and, if needed,
`PGPASSWORD` in a disposable PostgreSQL environment. The test role must be
able to create databases and install the vector and pg_trgm extensions.
Each trial creates and drops its own randomly named database.
With that environment, add `--postgres` to the benchmark to measure a reverse
and reapply with many models referring to the same table. Adding `--controls`
also exercises indexes, constraints, foreign keys and a data callback.
The benchmark checks the schema and migration records and excludes database
creation and teardown from the timings.

To exercise the longer PostgreSQL path, use the disposable database settings
above and run `python benchmarks/compare.py --postgres --models 100 --steps 46 --fields 1 --rounds 6`.
This creates a PostgreSQL parent with 99 related models, then adds one
nullable integer to the parent in each of 46 migrations. The SQLite case in
the same run creates 100 child tables in one migration. Compare median round
trips against your own history before drawing conclusions about suite time.
