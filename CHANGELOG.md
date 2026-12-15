# Changelog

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
