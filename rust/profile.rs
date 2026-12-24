//! Per-process observations. SQL text and bound values never enter a report.
use pyo3::{exceptions::PyValueError, prelude::*};
use serde::{Deserialize, Serialize};
use std::collections::{hash_map::DefaultHasher, BTreeMap};
use std::hash::{Hash, Hasher};
use std::time::Instant;

#[derive(Default, Deserialize, Serialize, Debug, Clone)]
struct Counters {
    database_ns: u64,
    queries: u64,
    writes: u64,
}

impl Counters {
    fn add(&mut self, other: &Self) {
        self.database_ns += other.database_ns;
        self.queries += other.queries;
        self.writes += other.writes;
    }
}

struct Active {
    class: String,
    fixture: bool,
    started: Instant,
    shareable: bool,
    stats: Counters,
    fingerprint: DefaultHasher,
}

#[derive(Debug, Deserialize, Serialize)]
struct Setup {
    class: String,
    fixture: bool,
    nanos: u64,
    stats: Counters,
    fingerprint: Option<u64>,
}

#[derive(Default, Debug, Deserialize, Serialize)]
struct Batch {
    worker: u32,
    elapsed_ns: u64,
    totals: Counters,
    samples: Vec<Setup>,
}

#[pyclass(module = "djangocord._native")]
pub struct Recorder {
    batch: Batch,
    started: Instant,
    active: Option<Active>,
}

fn elapsed(started: Instant) -> u64 {
    started.elapsed().as_nanos().min(u128::from(u64::MAX)) as u64
}

/// Drop the whitespace and comments that query taggers put before a statement.
fn statement(mut sql: &str) -> &str {
    loop {
        sql = sql.trim_start();
        let rest = if let Some(comment) = sql.strip_prefix("--") {
            comment.split_once('\n')
        } else if let Some(comment) = sql.strip_prefix("/*") {
            comment.split_once("*/")
        } else {
            return sql;
        };
        sql = rest.map_or("", |(_, rest)| rest);
    }
}

fn is_word(c: char) -> bool {
    c.is_alphanumeric() || matches!(c, '_' | '$')
}

fn keyword(sql: &str) -> &str {
    &sql[..sql.find(|c| !is_word(c)).unwrap_or(sql.len())]
}

fn matches_any(word: &str, choices: &[&str]) -> bool {
    choices.iter().any(|v| word.eq_ignore_ascii_case(v))
}

fn is_write(word: &str) -> bool {
    matches_any(word, &["INSERT", "UPDATE", "DELETE", "REPLACE", "MERGE"])
}

/// Whether a WITH statement writes, in a CTE body or in its main statement.
/// Only these positions count: FOR UPDATE and replace() are not writes.
fn cte_writes(mut sql: &str) -> bool {
    let (mut depth, mut previous, mut body) = (0usize, "", false);
    loop {
        sql = statement(sql);
        let Some(first) = sql.chars().next() else {
            return false;
        };
        let word = keyword(sql);
        let token = if !word.is_empty() {
            if is_write(word) && (body || (depth == 0 && previous == ")")) {
                return true;
            }
            if depth == 0 && matches_any(word, &["SELECT", "VALUES", "TABLE"]) {
                return false;
            }
            word
        } else if matches!(first, '\'' | '"' | '`') {
            // A doubled quote reads as two adjacent literals.
            let Some(end) = sql[1..].find(first) else {
                return false;
            };
            &sql[..end + 2]
        } else {
            &sql[..first.len_utf8()]
        };
        body = token == "(" && depth == 0 && matches_any(previous, &["AS", "MATERIALIZED"]);
        match token {
            "(" => depth += 1,
            ")" => depth = depth.saturating_sub(1),
            _ => {}
        }
        previous = token;
        sql = &sql[token.len()..];
    }
}

fn invalid(err: impl std::fmt::Display) -> PyErr {
    PyValueError::new_err(err.to_string())
}

#[pymethods]
impl Recorder {
    #[new]
    fn new() -> Self {
        Self {
            batch: Batch {
                worker: std::process::id(),
                ..Batch::default()
            },
            started: Instant::now(),
            active: None,
        }
    }

    #[pyo3(signature=(source,shareable,fixture=false))]
    fn begin(&mut self, source: String, shareable: bool, fixture: bool) -> PyResult<()> {
        if self.active.is_some() {
            return Err(invalid("Nested setup observation"));
        }
        self.active = Some(Active {
            class: source,
            fixture,
            shareable,
            started: Instant::now(),
            stats: Counters::default(),
            fingerprint: DefaultHasher::new(),
        });
        Ok(())
    }

    // Django invokes execute_wrapper for each cursor operation. Keep the hot path in
    // Rust. Drop the recorder borrow before calling the next wrapper (reentrancy).
    fn __call__<'py>(
        this: &Bound<'py, Self>,
        execute: &Bound<'py, PyAny>,
        sql: &Bound<'py, PyAny>,
        params: &Bound<'py, PyAny>,
        many: bool,
        context: &Bound<'py, PyAny>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let alias = context.get_item("connection")?.getattr("alias")?;
        let sql_text = sql.extract::<&str>().unwrap_or_default();
        this.borrow_mut()
            .query(sql_text, alias.extract::<&str>()?, many);
        let start = Instant::now();
        let result = execute.call1((sql, params, many, context));
        let duration = elapsed(start);
        let mut recorder = this.borrow_mut();
        recorder.batch.totals.database_ns += duration;
        if let Some(active) = recorder.active.as_mut() {
            active.stats.database_ns += duration;
        }
        result
    }

    fn query(&mut self, sql: &str, alias: &str, many: bool) {
        // Tags can hold a request or trace ID, so they stay out of the fingerprint.
        let sql = statement(sql);
        let verb = keyword(sql);
        let writes =
            (is_write(verb) || (verb.eq_ignore_ascii_case("WITH") && cte_writes(sql))) as u64;
        self.batch.totals.queries += 1;
        self.batch.totals.writes += writes;
        if let Some(active) = self.active.as_mut() {
            // A non-string SQL composition has no comparable template.
            active.shareable &= !sql.is_empty();
            active.stats.queries += 1;
            active.stats.writes += writes;
            alias.hash(&mut active.fingerprint);
            many.hash(&mut active.fingerprint);
            // Savepoint identifiers contain per-connection monotonically increasing counters.
            if matches_any(verb, &["SAVEPOINT", "RELEASE", "ROLLBACK"]) {
                verb.hash(&mut active.fingerprint);
            } else {
                sql.hash(&mut active.fingerprint);
            }
        }
    }

    fn end(&mut self, completed: bool) -> PyResult<()> {
        let a = self
            .active
            .take()
            .ok_or_else(|| invalid("Missing setup observation"))?;
        self.batch.samples.push(Setup {
            class: a.class,
            fixture: a.fixture,
            nanos: elapsed(a.started),
            fingerprint: (a.shareable && completed && a.stats.writes > 0)
                .then(|| a.fingerprint.finish()),
            stats: a.stats,
        });
        Ok(())
    }

    fn snapshot(&mut self) -> PyResult<String> {
        self.batch.elapsed_ns = elapsed(self.started);
        serde_json::to_string(&self.batch).map_err(invalid)
    }
}

#[derive(Default, Debug, Serialize, Deserialize)]
struct Class {
    name: String,
    #[serde(default)]
    fixture: bool,
    setups: usize,
    setup_ns: u64,
    #[serde(flatten)]
    stats: Counters,
    repeated: bool,
    #[serde(skip)]
    first: Option<u64>,
}

/// Snapshot only the counters from the test database creation scope. Suites
/// can run migrations of their own, which are outside this measurement.
#[derive(FromPyObject, Serialize, Deserialize)]
pub struct DatabasePlan {
    backend: String,
    forward_creates: u64,
    created_models: u64,
    forward_operations: u64,
    forward_joins: u64,
}

#[derive(Default, Serialize, Deserialize)]
struct Report {
    schema: u8,
    elapsed_ns: u64,
    #[serde(default, skip_serializing_if = "BTreeMap::is_empty")]
    phase_ns: BTreeMap<String, u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    database_migrations: Option<DatabasePlan>,
    workers: Vec<u64>,
    totals: Counters,
    classes: Vec<Class>,
    tests: Vec<String>,
    skipped: Vec<String>,
    expected_failures: Vec<String>,
    ran: usize,
    successful: bool,
}

fn aggregate(batches: impl IntoIterator<Item = Batch>) -> Report {
    let mut classes = BTreeMap::<(bool, String), Class>::new();
    let mut workers = BTreeMap::new();
    let mut total = Counters::default();
    for batch in batches {
        *workers.entry(batch.worker).or_insert(0u64) += batch.elapsed_ns;
        total.add(&batch.totals);
        for s in batch.samples {
            let row = classes
                .entry((s.fixture, s.class.clone()))
                .or_insert_with(|| Class {
                    name: s.class,
                    fixture: s.fixture,
                    first: s.fingerprint,
                    repeated: s.fingerprint.is_some(),
                    ..Class::default()
                });
            row.repeated &= s.fingerprint == row.first;
            row.stats.add(&s.stats);
            row.setup_ns += s.nanos;
            row.setups += 1;
        }
    }
    let mut classes: Vec<_> = classes.into_values().collect();
    for c in &mut classes {
        c.repeated &= c.setups > 1;
    }
    classes.sort_by_key(|c| std::cmp::Reverse(c.setup_ns));
    Report {
        schema: 1,
        totals: total,
        workers: workers.into_values().collect(),
        classes,
        ..Report::default()
    }
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
#[pyo3(signature=(batches, elapsed_ns, tests, ran, successful, skipped, expected_failures, *, phase_ns=None, database_migrations=None))]
pub fn summarize(
    batches: Vec<String>,
    elapsed_ns: u64,
    mut tests: Vec<String>,
    ran: usize,
    successful: bool,
    mut skipped: Vec<String>,
    mut expected_failures: Vec<String>,
    phase_ns: Option<BTreeMap<String, u64>>,
    database_migrations: Option<DatabasePlan>,
) -> PyResult<String> {
    let decoded = batches
        .iter()
        .map(|s| serde_json::from_str(s))
        .collect::<Result<Vec<Batch>, _>>()
        .map_err(invalid)?;
    let mut report = aggregate(decoded);
    tests.sort();
    skipped.sort();
    expected_failures.sort();
    report.elapsed_ns = elapsed_ns;
    report.phase_ns = phase_ns.unwrap_or_default();
    report.database_migrations = database_migrations;
    report.tests = tests;
    report.skipped = skipped;
    report.expected_failures = expected_failures;
    report.ran = ran;
    report.successful = successful;
    serde_json::to_string_pretty(&report).map_err(invalid)
}

fn parse(input: &str) -> PyResult<Report> {
    let report: Report = serde_json::from_str(input).map_err(invalid)?;
    if report.schema != 1 {
        return Err(invalid("Unsupported DjangoCord report schema"));
    }
    Ok(report)
}

#[pyfunction]
pub fn render(input: &str, limit: usize) -> PyResult<String> {
    use std::fmt::Write;
    let r = parse(input)?;
    let mut output = format!(
        "DjangoCord | tests {} | workers {} | {:.3}s | SQL calls {} ({:.3}s) | writes {}\n",
        r.ran,
        r.workers.len(),
        r.elapsed_ns as f64 / 1e9,
        r.totals.queries,
        r.totals.database_ns as f64 / 1e9,
        r.totals.writes
    );
    if let Some(total) = r.phase_ns.get("runner") {
        write!(output, "Django runner {:.3}s", *total as f64 / 1e9).unwrap();
        for (key, label) in [
            ("discovery", "discovery"),
            ("database_setup", "database setup"),
            ("checks", "checks"),
            ("suite", "suite"),
            ("database_teardown", "database teardown"),
        ] {
            if let Some(ns) = r.phase_ns.get(key) {
                write!(output, " | {label} {:.3}s", *ns as f64 / 1e9).unwrap();
            }
        }
        output.push('\n');
    }
    if let Some(plan) = &r.database_migrations {
        write!(output, "Test database migrations ({}) | ", plan.backend).unwrap();
        if plan.created_models == 0 && plan.forward_operations == 0 {
            writeln!(output, "no model operations accelerated").unwrap();
        } else {
            writeln!(
                output,
                "batched models {} | create batches {} | projected operations {} | registry rebuilds {}",
                plan.created_models,
                plan.forward_creates,
                plan.forward_operations,
                plan.forward_joins
            )
            .unwrap();
        }
    }
    let counts = r.classes.iter().filter(|c| c.repeated).count();
    if counts == 0 {
        writeln!(output, "No repeated setup writes detected.").unwrap();
    } else {
        writeln!(
            output,
            "Review repeated setup writes ({counts} {}).",
            if counts == 1 {
                "candidate"
            } else {
                "candidates"
            }
        )
        .unwrap();
        writeln!(
            output,
            "  setup s    SQL s  calls  queries   writes  source"
        )
        .unwrap();
        for row in r.classes.iter().filter(|c| c.repeated).take(limit) {
            writeln!(
                output,
                "{:>9.3} {:>8.3} {:>6} {:>8} {:>8}  {} {}",
                row.setup_ns as f64 / 1e9,
                row.stats.database_ns as f64 / 1e9,
                row.setups,
                row.stats.queries,
                row.stats.writes,
                if row.fixture { "fixture" } else { "TestCase" },
                row.name
            )
            .unwrap();
        }
    }
    Ok(output)
}

#[pyfunction]
pub fn compare(before: &str, after: &str) -> PyResult<String> {
    let a = parse(before)?;
    let b = parse(after)?;
    if [&a, &b]
        .iter()
        .any(|r| !r.successful || r.ran == 0 || r.ran != r.tests.len())
    {
        return Err(invalid(
            "Both suites must be successful, complete and nonempty",
        ));
    }
    if a.tests != b.tests || a.skipped != b.skipped || a.expected_failures != b.expected_failures {
        return Err(invalid(
            "Test identities, skips or expected failures differ",
        ));
    }
    use std::fmt::Write;
    let mut text = format!(
        "{} matching tests | {:.3}s -> {:.3}s | {} -> {} SQL calls | {} -> {} writes",
        a.ran,
        a.elapsed_ns as f64 / 1e9,
        b.elapsed_ns as f64 / 1e9,
        a.totals.queries,
        b.totals.queries,
        a.totals.writes,
        b.totals.writes
    );
    for (key, label) in [
        ("runner", "Django runner"),
        ("database_setup", "database setup"),
    ] {
        if let (Some(before), Some(after)) = (a.phase_ns.get(key), b.phase_ns.get(key)) {
            write!(
                text,
                " | {label} {:.3}s -> {:.3}s",
                *before as f64 / 1e9,
                *after as f64 / 1e9
            )
            .unwrap();
        }
    }
    Ok(text)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn capture(sql: &str, savepoint: &str, eligible: bool, completed: bool) -> Batch {
        let mut recorder = Recorder::new();
        for id in [1, 2] {
            recorder
                .begin("library.Example".to_string(), eligible, false)
                .unwrap();
            recorder.query(&format!("SAVEPOINT {savepoint}_{id}"), "default", false);
            recorder.query(sql, "default", false);
            recorder.end(completed).unwrap();
        }
        recorder.batch
    }

    #[test]
    fn groups_only_stable_and_completed_setups_with_writes() {
        let sql = "INSERT INTO items VALUES ('private marker', %s)";
        let r = aggregate([capture(sql, "save", true, true)]);
        assert!(r.classes[0].repeated);
        assert_eq!(r.classes[0].stats.writes, 2);
        assert_eq!(r.totals.queries, 4);
        let json = serde_json::to_string(&r).unwrap();
        assert!(!json.contains("private marker"));
        assert!(!json.contains("fingerprint"));
        for batch in [
            capture(sql, "save", false, true),
            capture(sql, "save", true, false),
            capture("SELECT 1", "save", true, true),
        ] {
            assert!(!aggregate([batch]).classes[0].repeated);
        }
    }

    fn writes(sql: &str) -> u64 {
        let mut recorder = Recorder::new();
        recorder.query(sql, "default", false);
        assert_eq!(recorder.batch.totals.queries, 1);
        recorder.batch.totals.writes
    }

    #[test]
    fn classifies_commented_and_cte_writes() {
        for sql in [
            "INSERT INTO t VALUES (%s)",
            "/* tag */ INSERT INTO t VALUES (%s)",
            "/* a */ /* b */\n-- c\n  update t SET a = %s",
            "-- tag\nDELETE FROM t",
            "INSERT/* tag */INTO t VALUES (%s)",
            "WITH x AS (SELECT 1) INSERT INTO t SELECT * FROM x",
            "/* tag */ with x(a, b) as (select ')', 'it''s') update t set a = 1",
            "WITH x AS (SELECT 1), y AS NOT MATERIALIZED (DELETE FROM t RETURNING id) SELECT * FROM y",
            "WITH RECURSIVE \"é)\" AS (/* c */ INSERT INTO t VALUES (1) RETURNING id) SELECT 1",
        ] {
            assert_eq!(writes(sql), 1, "{sql}");
        }
        for sql in [
            "",
            "-- INSERT INTO t",
            "/* INSERT",
            "/* INSERT */ SELECT 1",
            "(SELECT 1) UNION (SELECT 2)",
            "WITH x AS (SELECT 1) SELECT * FROM t FOR UPDATE",
            "WITH x AS (SELECT replace(a, 'b', 'c') FROM t) SELECT * FROM x",
            "WITH x AS (SELECT 'AS (INSERT' FROM t) SELECT * FROM x",
            "WITH \"update\" AS (SELECT 1) SELECT * FROM \"update\"",
            "WITH x AS (SELECT 'unterminated",
        ] {
            assert_eq!(writes(sql), 0, "{sql}");
        }
    }

    #[test]
    fn changing_tags_do_not_hide_repeated_setup() {
        let mut recorder = Recorder::new();
        for id in [1, 2] {
            recorder
                .begin("library.Example".to_string(), true, false)
                .unwrap();
            recorder.query(
                &format!("/* trace private-{id} */ INSERT INTO t VALUES (%s)"),
                "default",
                false,
            );
            recorder.end(true).unwrap();
        }
        let r = aggregate([recorder.batch]);
        assert!(r.classes[0].repeated);
        assert!(!serde_json::to_string(&r).unwrap().contains("private"));
    }

    #[test]
    fn different_sequences_and_singletons_are_excluded() {
        let mut a = capture("INSERT INTO t VALUES (%s)", "s", true, true);
        a.samples.pop();
        let mut b = capture("UPDATE t SET a = %s", "s", true, true);
        b.worker += 1;
        let r = aggregate([a, b]);
        assert!(!r.classes[0].repeated);
        assert_eq!(r.workers.len(), 2);
        assert_eq!(r.classes[0].setups, 3);
        let mut c = capture("DELETE FROM t", "s", true, true);
        c.samples.pop();
        assert!(!aggregate([c]).classes[0].repeated);
    }
}
