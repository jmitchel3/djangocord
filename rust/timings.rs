//! Fold unittest's --durations output by test class, including parallel runs.
use pyo3::prelude::*;
use std::collections::BTreeMap;

#[pyfunction]
pub fn rank(log: &str) -> Vec<(String, usize, f64)> {
    let mut classes = BTreeMap::<String, (usize, f64)>::new();
    for line in log.lines() {
        let Some((prefix, id)) = line
            .trim_end()
            .strip_suffix(')')
            .and_then(|s| s.rsplit_once(" ("))
        else {
            continue;
        };
        let Some((class, method)) = id.rsplit_once('.') else {
            continue;
        };
        let mut parts = prefix.split_whitespace().rev();
        if parts.next() != Some(method) || class.is_empty() || class.contains(char::is_whitespace) {
            continue;
        }
        let Some(seconds) = parts
            .next()
            .and_then(|s| s.strip_suffix('s'))
            .and_then(|n| n.parse::<f64>().ok())
        else {
            continue;
        };
        if !seconds.is_finite() || seconds < 0.0 {
            continue;
        }
        let (count, total) = classes.entry(class.into()).or_default();
        *count += 1;
        *total += seconds;
    }
    let mut rows: Vec<_> = classes
        .into_iter()
        .map(|(name, (n, t))| (name, n, t))
        .collect();
    rows.sort_by(|a, b| b.2.total_cmp(&a.2));
    rows
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn aggregates_valid_rows_only() {
        let rows = rank("prefix 1.2s   test_a (app.T.test_a)\n0.8s test_b (app.T.test_b)\n1.4s test_c (app.V.test_c)\nNaNs t (a.t)\n-2s t (a.t)\nRan 3 tests in 2s");
        assert_eq!(
            rows,
            vec![("app.T".into(), 2, 2.0), ("app.V".into(), 1, 1.4)]
        );
    }
}
