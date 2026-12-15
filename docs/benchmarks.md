# Benchmark DjangoCord

## Linux CI results for 0.0.3

The [release benchmark](https://github.com/jmitchel3/djangocord/actions/runs/49630076861/job/152848668571)
used the Linux x86-64 release wheel, a standard GitHub-hosted Ubuntu 24.04
runner, CPython 3.12 and Django 5.2.20. Each timed comparison alternated
execution order. The medians below cover six rounds for fresh migrations,
fixtures and scheduling and four rounds for rollback and restoration.

| Workload | Django | DjangoCord |
| --- | ---: | ---: |
| Fresh PostgreSQL migration, parent and 80 children | 0.977 s | 0.197 s |
| Fresh SQLite migration, parent and 80 children | 0.810 s | 0.039 s |
| PostgreSQL rollback and restoration, 40 related models | 0.101 s | 0.053 s |
| PostgreSQL indexes, constraints, foreign keys and a callback | 0.210 s | 0.164 s |
| SQLite rollback of Django's bundled apps and restoration | 0.173 s | 0.175 s |
| SQLite, 100 tests using explicit class setup | 0.220 s | 0.083 s |
| Uneven two-worker SQLite suite, warm scheduling history | 1.933 s | 1.435 s |

The first run to collect scheduling history took 2.048 s. The fixture
change reduced writes from 3,300 to 132. The fresh migration case exercises
a favorable dependency graph. These timings cover individual workloads and
cannot be summed or multiplied to predict a full CI job's speedup.

## Local reproduction

The local measurements below come from one Apple Silicon Mac, CPython 3.14.0,
Django 5.2.20, SQLite in memory and a disposable PostgreSQL 17.12 service
in Docker. They describe specific workloads. Host load and database latency
varied during the runs. Use the scripts on your own runners before projecting
whole-job savings.

Install the package in an isolated environment, then run the scripts from
the matching source checkout or unpacked source distribution.

```sh
python -m pip install 'djangocord[test]==0.0.3'
python benchmarks/fresh.py --rounds 6 --models 20 40 80 160
python benchmarks/compare.py --rounds 4 --models 40 --controls --profile
python benchmarks/fixtures.py --rows 32 --tests 100 --rounds 6
python benchmarks/schedule.py --queries 1200 --rounds 10
```

For PostgreSQL, configure the [disposable service](migrations.md#verify-and-benchmark)
first. Use a dedicated role and instance that can create and drop the temporary
databases. Each trial creates its own database.

```sh
python -m pip install 'psycopg[binary]' pgvector
DFM_TEST_POSTGRES=1 python benchmarks/fresh.py --postgres --models 40 80 --rounds 4
DFM_TEST_POSTGRES=1 python benchmarks/compare.py --postgres --models 40 --rounds 4 --controls --profile
```

## Fresh test database

One migration creates a parent and N children with foreign keys to that
parent. The benchmark times the migration executor after a clean database
is available. It compares schemas, migration records and model relationships.
It counts calls to `ModelState.render` separately from timed runs.
The tables report medians with alternating order.

| Database | Children | Django renders | DjangoCord renders | Django | DjangoCord |
| --- | ---: | ---: | ---: | ---: | ---: |
| SQLite | 20 | 231 | 21 | 0.052 s | 0.013 s |
| SQLite | 40 | 861 | 41 | 0.137 s | 0.018 s |
| SQLite | 80 | 3,321 | 81 | 0.632 s | 0.044 s |
| SQLite | 160 | 13,041 | 161 | 2.632 s | 0.066 s |
| PostgreSQL | 40 | 861 | 41 | 0.912 s | 0.595 s |
| PostgreSQL | 80 | 3,321 | 81 | 1.192 s | 0.528 s |

On this graph Django repeatedly rebuilds the growing group of related
models. The number of model renders grows quadratically. The eligible
DjangoCord path renders each class once. This linear render count
doesn't imply linear runtime for the entire migration. SQL, indexes and
transactions still take time. PostgreSQL illustrates the difference.

## Rollback and restoration

Four rounds, including both directions. Each case checks the results of
stock Django, the Python reference planner and the Rust planner. The table
shows the stock and Rust timings. The separate graph-only microbenchmark
in `compare.py` is excluded.

| Operation | Django | DjangoCord |
| --- | ---: | ---: |
| SQLite, 40 children | 0.413 s | 0.037 s |
| SQLite, ten data migrations | 0.020 s | 0.021 s |
| SQLite, Django admin, auth, contenttypes and sessions | 0.139 s | 0.152 s |
| PostgreSQL, 40 related models | 0.098 s | 0.062 s |
| PostgreSQL, indexes, constraints, foreign keys and a data callback | 0.227 s | 0.177 s |

The last two SQLite controls illustrate low-benefit workloads. A data
callback still performs the same application work, and the planner itself
has a cost.

## Repeated fixture writes

The same 100 SQLite tests create 32 rows in each `setUp`, then read and
update one. A second version declares those rows once with
`FastTestCase.shared_data`. Each test verifies both its object and the
database start with the original values. Reports from a separate profiled
pass check matching IDs and write counts. Six alternating unprofiled rounds
timed suite execution, excluding database creation.

| Setup | Writes | SQL calls | Median |
| --- | ---: | ---: | ---: |
| Per-test inserts | 3,300 | 3,801 | 0.161 s |
| Per-class inserts | 132 | 633 | 0.055 s |

This saving comes from a deliberate test change. Django's own
`setUpTestData` can provide the same reuse. The profiler helps locate the
classes to review.

## Parallel scheduling

Nine test classes run real SQLite queries on two workers. Eight classes
issue 1,200 reads each. The last issues 9,600. The script verifies all
nine test IDs on every pass and measures the entire subprocess, including
worker startup. The first DjangoCord run took 3.155 s. Across ten pairs,
the median was 3.048 s for stock Django and 2.454 s with timing history.

The result is sensitive to worker startup and host contention. An earlier
four-pair run with 1,000 reads per short class went the other way, from
2.757 s to 3.006 s. A projected improvement only changes the queue.
One unsplittable slow class can still determine the total runtime.

## Evaluate a project

1. Measure fresh database setup and test execution separately. Keep the
   same database backend, inputs and worker count throughout.
2. Run stock Django, then each feature independently. For a fresh schema,
   compare migration records, schema, data from migrations and callback
   results. For rollback tests, check restoration to the original leaves.
3. Collect matching profiles to check test outcomes. Repeat without
   instrumentation and alternate the order. Record cold and warm histories
   separately. Include worker startup and database teardown in job totals.
4. Keep the faster configuration only when it preserves coverage and the
   improvement survives multiple runs. See the [CI guide](tests.md).
