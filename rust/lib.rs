//! Incremental dependency graph for Django's temporary migration registry.
//! Based on the dependency analysis in django-fastmig (see NOTICE).
mod create;
mod history;
mod profile;
mod timings;
use pyo3::prelude::*;
use std::collections::{HashMap, HashSet};

type Key = (String, String);

/// Intern labels once. The traversal uses integer IDs, including through cycles.
#[pyclass(module = "djangocord._native")]
#[derive(Default)]
struct Planner {
    ids: HashMap<Key, usize>,
    labels: Vec<Key>,
    targets: Vec<HashSet<usize>>,
    incoming: Vec<HashSet<usize>>,
    present: Vec<bool>,
    visited: Vec<u64>,
    generation: u64,
}

impl Planner {
    fn intern(&mut self, key: Key) -> usize {
        if let Some(&id) = self.ids.get(&key) {
            return id;
        }
        let id = self.labels.len();
        self.ids.insert(key.clone(), id);
        self.labels.push(key);
        self.targets.push(HashSet::new());
        self.incoming.push(HashSet::new());
        self.present.push(false);
        self.visited.push(0);
        id
    }

    fn replace(&mut self, id: usize, edges: Vec<Key>) -> Vec<usize> {
        let next: HashSet<_> = edges.into_iter().map(|key| self.intern(key)).collect();
        let mut dirty = vec![id];
        for &target in self.targets[id].difference(&next) {
            self.incoming[target].remove(&id);
            dirty.push(target);
        }
        for &target in next.difference(&self.targets[id]) {
            self.incoming[target].insert(id);
            dirty.push(target);
        }
        self.targets[id] = next;
        dirty
    }

    // A retained model must never point to a newly rendered class in another
    // snapshot. Rebuild the referring models instead of mutating their fields.
    fn affected(&mut self, mut pending: Vec<usize>, delay: bool) -> Vec<Key> {
        // In the scratch registry Django permits a local reload for a delayed
        // edit. Changing any relation still requires the full traversal.
        let local = delay && pending.len() == 1;
        if local {
            pending.extend(&self.incoming[pending[0]]);
        }
        self.generation = self.generation.wrapping_add(1);
        if self.generation == 0 {
            self.visited.fill(0);
            self.generation = 1;
        }
        let mut result = Vec::new();
        while let Some(id) = pending.pop() {
            if self.visited[id] == self.generation || !self.present[id] {
                continue;
            }
            self.visited[id] = self.generation;
            result.push(self.labels[id].clone());
            if !local {
                pending.extend(&self.incoming[id]);
            }
        }
        result.sort_unstable();
        result
    }
}

#[pymethods]
impl Planner {
    #[new]
    fn new(rows: Vec<(Key, Vec<Key>)>) -> Self {
        let mut index = Self::default();
        for (key, edges) in rows {
            let id = index.intern(key);
            index.present[id] = true;
            index.replace(id, edges);
        }
        index
    }

    #[pyo3(signature = (key, edges, delay=false))]
    fn update(&mut self, key: Key, edges: Vec<Key>, delay: bool) -> Vec<Key> {
        let id = self.intern(key);
        self.present[id] = true;
        let dirty = self.replace(id, edges);
        self.affected(dirty, delay)
    }

    /// Evict stale classes from a private forward registry. New inbound
    /// references register directly on the existing target. Removing a
    /// reference also invalidates the old target's reverse descriptors.
    fn revise(&mut self, key: Key, edges: Vec<Key>, obsolete: Vec<Key>) -> Vec<Key> {
        let id = self.intern(key);
        self.present[id] = true;
        self.replace(id, edges);
        let mut dirty = vec![id];
        dirty.extend(obsolete.iter().filter_map(|key| self.ids.get(key).copied()));
        self.affected(dirty, false)
    }

    /// Collect the models needed to render a set of tables, following
    /// *outgoing* references. A missing target requires the full Django state.
    fn dependencies(&self, roots: Vec<Key>) -> Option<Vec<Key>> {
        let mut pending = Vec::with_capacity(roots.len());
        for key in roots {
            pending.push(*self.ids.get(&key)?);
        }
        let mut seen = HashSet::new();
        while let Some(id) = pending.pop() {
            if !self.present[id] {
                return None;
            }
            if seen.insert(id) {
                pending.extend(&self.targets[id]);
            }
        }
        let mut result: Vec<_> = seen.into_iter().map(|id| self.labels[id].clone()).collect();
        result.sort_unstable();
        Some(result)
    }

    fn remove(&mut self, key: Key) {
        if let Some(&id) = self.ids.get(&key) {
            self.replace(id, Vec::new());
            self.present[id] = false;
        }
    }
}

#[pymodule]
fn _native(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_function(wrap_pyfunction!(create::create_cost, module)?)?;
    module.add_function(wrap_pyfunction!(timings::rank, module)?)?;
    module.add_class::<history::History>()?;
    module.add_class::<profile::Recorder>()?;
    module.add_function(wrap_pyfunction!(profile::summarize, module)?)?;
    module.add_function(wrap_pyfunction!(profile::render, module)?)?;
    module.add_function(wrap_pyfunction!(profile::compare, module)?)?;
    module.add_class::<Planner>()
}

#[cfg(test)]
mod tests {
    use super::*;
    fn key(name: &str) -> Key {
        ("example".to_owned(), name.to_owned())
    }

    #[test]
    fn dependencies_follow_outgoing_edges_and_require_complete_models() {
        let mut graph = Planner::new(vec![
            (key("a"), vec![key("b")]),
            (key("b"), vec![key("a")]),
            (key("c"), vec![key("a")]),
        ]);
        assert_eq!(
            graph.dependencies(vec![key("a")]),
            Some(vec![key("a"), key("b")])
        );
        assert_eq!(graph.dependencies(vec![key("missing")]), None);
        graph.remove(key("a"));
        assert_eq!(graph.dependencies(vec![key("c")]), None);
        graph.update(key("a"), vec![], false);
        assert_eq!(
            graph.dependencies(vec![key("c")]),
            Some(vec![key("a"), key("c")])
        );
    }

    #[test]
    fn delayed_reload_stops_at_direct_dependents_unless_edges_change() {
        let mut graph = Planner::new(vec![
            (key("a"), vec![]),
            (key("b"), vec![key("a")]),
            (key("c"), vec![key("b")]),
        ]);
        assert_eq!(
            graph.update(key("a"), vec![], true),
            vec![key("a"), key("b")]
        );
        assert_eq!(
            graph.update(key("a"), vec![key("b")], true),
            vec![key("a"), key("b"), key("c")]
        );
    }

    #[test]
    fn cycles_diamonds_and_disconnected_components() {
        let mut graph = Planner::new(vec![
            (key("a"), vec![key("c")]),
            (key("b"), vec![key("a")]),
            (key("c"), vec![key("a"), key("b")]),
            (key("d"), vec![]),
        ]);
        assert_eq!(
            graph.update(key("a"), vec![key("c")], false),
            vec![key("a"), key("b"), key("c")]
        );
        assert_eq!(graph.update(key("d"), vec![], false), vec![key("d")]);
    }

    #[test]
    fn forward_edits_invalidate_only_current_dependents_and_old_reverse_targets() {
        let mut graph = Planner::new(vec![
            (key("parent"), vec![]),
            (key("child"), vec![key("parent")]),
            (key("other"), vec![key("parent")]),
        ]);
        assert_eq!(
            graph.revise(key("new"), vec![key("child")], vec![]),
            vec![key("new")]
        );
        assert_eq!(
            graph.revise(key("child"), vec![key("parent")], vec![]),
            vec![key("child"), key("new")]
        );
        assert_eq!(
            graph.revise(key("child"), vec![], vec![key("parent")]),
            vec![key("child"), key("new"), key("other"), key("parent")]
        );
        assert_eq!(
            graph.dependencies(vec![key("new")]),
            Some(vec![key("child"), key("new")])
        );
    }

    #[test]
    fn removal_and_recreation_preserve_inbound_edges() {
        let mut graph = Planner::new(vec![(key("book"), vec![key("author")])]);
        assert_eq!(
            graph.update(key("author"), vec![], false),
            vec![key("author"), key("book")]
        );
        graph.remove(key("author"));
        assert_eq!(
            graph.update(key("book"), vec![key("author")], false),
            vec![key("book")]
        );
        assert_eq!(
            graph.update(key("author"), vec![], false),
            vec![key("author"), key("book")]
        );
        graph.remove(key("book"));
        assert_eq!(
            graph.update(key("author"), vec![], false),
            vec![key("author")]
        );
    }

    #[test]
    fn changing_a_relation_marks_both_targets() {
        let mut graph = Planner::new(vec![
            (key("a"), vec![]),
            (key("b"), vec![]),
            (key("c"), vec![key("a")]),
        ]);
        assert_eq!(
            graph.update(key("c"), vec![key("b")], false),
            vec![key("a"), key("b"), key("c")]
        );
        assert_eq!(graph.update(key("a"), vec![], false), vec![key("a")]);
    }
}
