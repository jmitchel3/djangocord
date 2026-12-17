//! Timing history is a scheduling hint. It never selects or removes tests.
//! Estimate the finish time under the runner's dispatch rules before reordering.
use pyo3::{exceptions::PyValueError, prelude::*};
use serde::{Deserialize, Serialize};
use std::cmp::Reverse;
use std::collections::{BTreeMap, BinaryHeap};

type Group = (String, usize, usize); // stable name, number of tests, priority band
type Observation = (String, usize, u64);
type Plan = (Vec<usize>, u64, u64, usize);

#[derive(Clone, Debug, Default, Serialize, Deserialize)]
struct Span {
    tests: usize,
    ns: u64,
    age: u8,
}

impl Span {
    fn scaled(&self, count: usize) -> u64 {
        (u128::from(self.ns) * count as u128 / self.tests.max(1) as u128)
            .clamp(1, u128::from(u64::MAX)) as u64
    }
}

#[pyclass(module = "djangocord._native")]
#[derive(Debug, Serialize, Deserialize)]
pub struct History {
    schema: u8,
    runner: String,
    groups: BTreeMap<String, Span>,
}

fn makespan(order: &[usize], durations: &[u64], workers: usize) -> u64 {
    let mut slots: BinaryHeap<_> = vec![Reverse(0_u64); workers.max(1).min(order.len())].into();
    let mut last = 0;
    for &index in order {
        let Reverse(ready) = slots.pop().unwrap();
        let finish = ready.saturating_add(durations[index]);
        slots.push(Reverse(finish));
        last = last.max(finish);
    }
    last
}

#[derive(Clone, Copy, Default)]
struct XdistWorker {
    finish: u64,
    // At refill time one or two tests remain. If two, when does the first end?
    penultimate: Option<u64>,
}

impl XdistWorker {
    /// xdist 3.8/3.9 requests one more group when at most two *tests*
    /// remain, initially and after each test completion.
    fn assign(&mut self, tests: usize, ns: u64) -> u64 {
        let start = self.finish;
        self.finish = start.saturating_add(ns);
        if tests <= 1 {
            // A singleton allows another refill on the next completion.
            // On the first assignment this worker can prefetch immediately.
            let refill = self.penultimate.unwrap_or(start);
            self.penultimate = self.penultimate.map(|_| start);
            return refill;
        }
        // History stores group totals. Assume equal test costs and jump
        // straight to the last two tests, even for very large groups.
        let remaining = |n: u128| (u128::from(ns) * n / tests as u128) as u64;
        self.penultimate = Some(start.saturating_add(ns - remaining(1)));
        start.saturating_add(ns - remaining(2))
    }
}

fn xdist_makespan(order: &[usize], groups: &[Group], durations: &[u64], workers: usize) -> u64 {
    let mut slots = vec![XdistWorker::default(); workers];
    let mut requests = BinaryHeap::new();
    for (position, &index) in order.iter().enumerate() {
        // Give every worker its first group before any worker can prefetch.
        // Simultaneous initial requests are served in the same worker order.
        let worker = if position < workers {
            position
        } else {
            let Reverse((_, worker)) = requests.pop().unwrap();
            worker
        };
        let refill = slots[worker].assign(groups[index].1, durations[index]);
        requests.push(Reverse((refill, worker)));
    }
    slots.iter().map(|slot| slot.finish).max().unwrap_or(0)
}

#[pymethods]
impl History {
    #[new]
    #[pyo3(signature=(runner, data=None))]
    fn new(runner: String, data: Option<&str>) -> PyResult<Self> {
        let Some(text) = data else {
            return Ok(Self {
                schema: 1,
                runner,
                groups: BTreeMap::new(),
            });
        };
        let history: Self = serde_json::from_str(text)
            .map_err(|_| PyValueError::new_err("Malformed DjangoCord timing history"))?;
        if history.schema != 1
            || runner != history.runner
            || history.groups.values().any(|v| v.tests == 0 || v.ns == 0)
        {
            return Err(PyValueError::new_err(
                "Incompatible DjangoCord timing history",
            ));
        }
        Ok(history)
    }

    /// Always return a permutation of the CURRENT discovery indices. A stale
    /// entry only affects a duration estimate, never the set of work to run.
    fn plan(&self, groups: Vec<Group>, workers: usize) -> Plan {
        let original: Vec<_> = (0..groups.len()).collect();
        let mut costs: Vec<_> = groups
            .iter()
            .filter_map(|(name, _, _)| self.groups.get(name).map(|s| s.scaled(1)))
            .collect();
        let known = costs.len();
        if known == 0 || workers < 2 || groups.len() <= workers {
            return (original, 0, 0, known);
        }
        let median = *costs.select_nth_unstable(known / 2).1;
        let durations: Vec<_> = groups
            .iter()
            .map(|(name, count, _)| {
                self.groups
                    .get(name)
                    .map(|s| s.scaled(*count))
                    .unwrap_or_else(|| median.saturating_mul(*count as u64))
            })
            .collect();
        let mut candidate = original.clone();
        // Preserve discovery failures and Django's test-type boundaries.
        // For equal costs prefer the project's original order.
        for band in candidate.chunk_by_mut(|&a, &b| groups[a].2 == groups[b].2) {
            band.sort_by_key(|&i| Reverse(durations[i]));
        }
        let xdist = matches!(self.runner.as_str(), "pytest-loadfile" | "pytest-loadscope");
        if xdist
            && groups.len() <= 2 * workers
            && groups.iter().all(|g| g.1 <= 2 && g.2 == groups[0].2)
        {
            // All work is assigned at startup. Start the longest groups
            // together, giving the largest prefetch to the lightest worker.
            candidate[..workers].sort_by_key(|&i| durations[i]);
        }
        let estimate = |order: &[usize]| {
            if xdist {
                xdist_makespan(order, &groups, &durations, workers)
            } else {
                makespan(order, &durations, workers)
            }
        };
        let baseline = estimate(&original);
        let predicted = estimate(&candidate);
        if baseline.saturating_sub(predicted) > baseline / 100 {
            (candidate, baseline, predicted, known)
        } else {
            (original, baseline, baseline, known)
        }
    }

    /// Update once after a successful, complete run. Smooth timing noise and
    /// retain unobserved groups for a bounded number of partial suite runs.
    fn update(&mut self, observations: Vec<Observation>) -> PyResult<String> {
        let mut current = BTreeMap::<String, Span>::new();
        for (name, tests, ns) in observations {
            if tests == 0 {
                continue;
            }
            let slot = current.entry(name).or_default();
            slot.tests = slot.tests.saturating_add(tests);
            slot.ns = slot.ns.saturating_add(ns.max(1));
        }
        self.groups.retain(|_, span| {
            span.age = span.age.saturating_add(1);
            span.age <= 30
        });
        for (name, mut span) in current {
            if let Some(old) = self.groups.get(&name) {
                // 2/3 weight on the latest completed sample.
                span.ns =
                    ((2 * u128::from(span.ns) + u128::from(old.scaled(span.tests))) / 3) as u64;
            }
            self.groups.insert(name, span);
        }
        serde_json::to_string(self).map_err(|e| PyValueError::new_err(e.to_string()))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn timed(values: &[u64]) -> (History, Vec<Group>) {
        let mut h = History::new("django".into(), None).unwrap();
        let groups: Vec<_> = (0..values.len()).map(|i| (i.to_string(), 1, 0)).collect();
        h.update(
            groups
                .iter()
                .zip(values)
                .map(|((name, n, _), &t)| (name.clone(), *n, t))
                .collect(),
        )
        .unwrap();
        (h, groups)
    }

    #[test]
    fn batches_only_when_expected_to_improve_and_preserves_ties() {
        let (h, mut jobs) = timed(&[1, 1, 1, 1, 4]);
        assert_eq!(h.plan(jobs.clone(), 2), (vec![4, 0, 1, 2, 3], 6, 4, 5));
        jobs[4].2 = 1;
        assert_eq!(h.plan(jobs, 2), (vec![0, 1, 2, 3, 4], 6, 6, 5));
    }

    #[test]
    fn xdist_prefetch_can_prevent_a_reorder_or_reduce_the_expected_gain() {
        let (mut h, jobs) = timed(&[375, 200, 25, 200]);
        assert_eq!(h.plan(jobs.clone(), 2), (vec![0, 1, 3, 2], 425, 400, 4));
        h.runner = "pytest-loadfile".into();
        // xdist pairs 0 + 2 and 1 + 3. Sorting would give one worker 575.
        assert_eq!(h.plan(jobs, 2), (vec![0, 1, 2, 3], 400, 400, 4));

        let (mut h, jobs) = timed(&[10, 10, 10, 10, 40]);
        h.runner = "pytest-loadscope".into();
        assert_eq!(h.plan(jobs, 2), (vec![4, 0, 1, 2, 3], 60, 50, 5));
    }

    #[test]
    fn xdist_refills_by_pending_tests_across_group_boundaries() {
        let (mut h, mut jobs) = timed(&[10, 19, 10, 1, 100]);
        h.runner = "pytest-loadfile".into();
        jobs[0].1 = 4;
        jobs[1].1 = 2;
        // Only the second worker prefetches at startup. It takes another
        // group at t=19. At t=20 the first worker gets the 100-unit group.
        assert_eq!(h.plan(jobs, 2), (vec![4, 0, 1, 2, 3], 140, 138, 5));
    }

    #[test]
    fn xdist_pairs_short_groups_with_long_ones_when_all_work_is_prefetched() {
        let (mut h, jobs) = timed(&[375, 200, 200, 25]);
        h.runner = "pytest-loadscope".into();
        assert_eq!(h.plan(jobs, 2), (vec![1, 0, 2, 3], 575, 400, 4));

        // With only one group to prefetch, the longest group should run alone.
        let (mut h, jobs) = timed(&[100, 20, 10]);
        h.runner = "pytest-loadfile".into();
        assert_eq!(h.plan(jobs, 2), (vec![1, 0, 2], 110, 100, 3));
    }

    #[test]
    fn stale_unknown_and_duplicate_groups_never_affect_coverage() {
        let (h, jobs) = timed(&[1, 2, 1, 6, 1, 1, 90, 4, 2, 9, 3, 12]);
        for w in 0..=15 {
            for count in 0..=jobs.len() {
                let mut current = jobs[..count].to_vec();
                current.push(("new".into(), 2, 0));
                current.push(("new".into(), 1, 0));
                let (mut order, old, new, known) = h.plan(current, w);
                order.sort_unstable();
                assert_eq!(order, (0..count + 2).collect::<Vec<_>>());
                assert_eq!(known, count);
                assert!(new <= old);
            }
        }
    }

    #[test]
    fn round_trips_scales_smooths_and_expires() {
        let (mut h, _) = timed(&[100, 50]);
        let data = h
            .update(vec![("0".into(), 2, 20), ("0".into(), 1, 10)])
            .unwrap();
        let mut next = History::new("django".into(), Some(&data)).unwrap();
        assert_eq!(next.groups["0"].scaled(3), 120);
        for _ in 0..30 {
            next.update(vec![]).unwrap();
        }
        assert!(!next.groups.contains_key("1"));
        assert!(next.groups.contains_key("0"));
    }
}
