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

Use `--cord-migrate` with `djangocord test`, a DjangoCord test runner, or
the explicit pytest plugin. In a standalone test process, you can instead
wrap test database creation in `accelerated(forward=True)`. The default
`accelerated()` retains the original rollback and restoration behavior.

```python
from django.test.utils import setup_databases, teardown_databases
from djangocord.migrate import accelerated


with accelerated(forward=True) as stats:
    databases = setup_databases(verbosity=1, interactive=False)
try:
    print(stats.forward_creates, stats.created_models)
    print(stats.forward_operations, stats.forward_joins)
finally:
    teardown_databases(databases, verbosity=1)
```

Use only disposable test database settings with this example. The planner
doesn't create a permanent database or a migration cache. Django executes
the SQL in the original order with its own schema editor and transaction
settings. DjangoCord never fakes a migration or retries SQL after a failure.
If a test configuration already disables migrations, database creation
has no migration work to accelerate.

### Related table creation on SQLite and PostgreSQL

For migrations made entirely of ordinary, ordered `CreateModel` operations,
Rust estimates the cost of repeatedly rendering each connected group. It
requires dependencies to exist before each operation and a margin to pay
for a separate registry. This path builds each new class once and returns
a full registry. It declines unknown fields, mixed operations, inheritance,
unresolved relations and other shapes it cannot plan.

Projects can apply this optimization after Django's auth and contenttypes
migrations. DjangoCord recognizes the built-in historical managers on
`User`, `Group`, `Permission` and `ContentType`. Custom managers, subclasses
and managers on the new tables still prevent this batch.

`stats.forward_creates` counts these migrations and `stats.created_models`
counts their tables. The planner's cost estimate is a selection heuristic.
Use a separate profiled run for actual render counts.

### Mixed migrations on SQLite and PostgreSQL

DjangoCord can also render a working set of tables and their outgoing
dependencies for built-in schema operations. The native graph invalidates
stale model classes when a relation changes. Adjacent eligible operations
can reuse the registry across migrations, with SQL and migration records
still handled by Django at each step.

On both databases, DjangoCord looks ahead up to 12 operations to estimate
how many model classes Django would reload. It starts a private registry
only when the estimated savings cover the working set and a full registry
rebuild. It checks each operation again when Django reaches it. Key changes
that can rebuild referencing tables and field additions or alterations
with callable defaults use Django's complete registry.

This path covers eligible table creation, field additions, simple non-key
column changes and removals, index and constraint changes, unique-together
and model options. It rebuilds a full registry before data callbacks,
custom operations and the final return. A migration can switch between
both paths. `stats.forward_operations` counts completed projected operations.
`stats.forward_joins` counts full registry rebuilds after them.

Fake runs, custom executors, custom progress callbacks, unknown schema
editors and routers prevent this mixed path. Unresolved relations, live
models from unmigrated apps and observable `class_prepared` receivers also
exclude private registries. An exception is the verified non-inheriting
`HistoricalRecords.finalize` listener from django-simple-history 3.13.0,
which ignores historical model classes. Other versions or additional
unknown receivers keep the conservative behavior.

Verify schema, generated data, migration records, callbacks and rollback
behavior on your project before adopting either optimization.
See [benchmarks](benchmarks.md) for reproducible workloads and controls.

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
enabling it in CI. Forward-only migration runs use Django unless you explicitly set `forward=True`.
The planner supports SQLite and PostgreSQL. It checks the applied steps from
the first through the last rollback snapshot, including any retained steps in
between. Django builds the earlier state. The planner checks its models before
reusing that state and ignores future, unapplied operations.

Rollback preparation supports field and model renames, manager changes,
plain Python mixins before `models.Model` and the database-only
`TrigramExtension` and `VectorExtension` operations. The extension packages
are optional. Django handles fake rollbacks, unknown operations in the
rendered interval, proxy models and multi-table inheritance.
If a model deleted in that interval may have relations, DjangoCord delegates
the rollback to Django before the first reversal (`deleted_relation`). A reverse
data migration can still see those relations on a surviving model even after
the related model was deleted.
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
