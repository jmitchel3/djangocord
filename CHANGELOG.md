# Changelog

## Unreleased

- Count writes after leading SQL comments and in `WITH` statements, so
  `--cord-report` finds repeated setup in projects that tag their queries.

## 0.0.5

- Account for queued tests when deciding whether to reorder pytest-xdist
  files and scopes. Timing-based scheduling supports xdist 3.8 and 3.9.
  Other versions keep xdist's order and can still record timings.
- Accelerate eligible mixed SQLite migrations during fresh test database
  setup with `--cord-migrate`. On SQLite and PostgreSQL, estimate model
  reload costs before starting a batch and skip isolated changes when a
  full registry rebuild would outweigh the savings.
- Allow related table creation batches after Django's built-in auth and
  contenttypes migrations on SQLite and PostgreSQL.

## 0.0.4

- Keep reverse data migration results identical to Django after a related
  model is deleted. DjangoCord delegates those rollbacks to Django before
  the first reversal and reports the `deleted_relation` fallback.
- Publish pytest reports and timing history only after pytest returns its
  final status. A late failure, exception or interruption leaves existing
  history unchanged.
- Count pytest 9 subtests once under their parent test. With `--dist=each`,
  verify every xdist worker separately and keep one ID per execution.
- Record the Django test IDs that actually ran, so `djangocord compare`
  rejects a suite that a custom runner changed after discovery. Regenerate
  comparison baselines made with such runners.
- Release completed test instances during profiling and keep subtest
  assertion failures intact in parallel runs.
- Add a [real-history benchmark](docs/benchmarks.md#real-migration-histories)
  for pinned Wagtail, django-allauth and django-oscar migrations on SQLite
  and PostgreSQL.

## 0.0.3

- Move the Rust planner and Django integration from django-fast-migrate into
  `djangocord[migrate]`. Switch imports to `djangocord.migrate`. Keep rollback
  planning as the default and expose phase timings and fallback reasons.
- Add opt-in fresh test database acceleration for SQLite and PostgreSQL,
  including mixed PostgreSQL schema changes. Extend integration coverage to
  Django 5.2, 6.0 and 6.1.
- Add `djangocord test`, Django test runner mixins, a Rust scheduler for
  parallel test classes and `FastTestCase` for explicitly shared test data.
- Add an explicit pytest plugin with setup profiling and timing-based
  scheduling for pytest-xdist's loadfile and loadscope modes.
- Report Django runner phases and migration work during test database setup.
  Save parallel history after successful teardown.
- Record SQL and setup costs without persisting raw queries. Add
  `djangocord report` and `djangocord compare` for local analysis.
- Include [reproducible benchmarks](docs/benchmarks.md) and
  [CI adoption guidance](docs/tests.md).

## 0.0.2

- Publish the initial native distribution with the `djangocord timings`
  command for ranking Django test classes by reported duration.
