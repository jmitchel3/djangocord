//! Decide whether a forward-only group of CREATEs can be rendered incrementally.
//! Build the graph once. A union-find forest gives the number of existing
//! neighbours that Django would otherwise retrace at each insertion.
use super::Key;
use pyo3::prelude::*;
use std::collections::HashMap;

type Row = (Key, Vec<Key>);

#[derive(Default)]
struct Components {
    ids: HashMap<Key, usize>,
    parent: Vec<usize>,
    size: Vec<usize>,
}

impl Components {
    fn add(&mut self, key: Key) -> Option<usize> {
        let id = self.parent.len();
        if self.ids.insert(key, id).is_some() {
            return None;
        }
        self.parent.push(id);
        self.size.push(1);
        Some(id)
    }

    fn root(&mut self, mut id: usize) -> usize {
        while self.parent[id] != id {
            self.parent[id] = self.parent[self.parent[id]];
            id = self.parent[id];
        }
        id
    }

    fn connect(&mut self, id: usize, edges: &[Key]) -> Option<usize> {
        let mut a = self.root(id);
        for key in edges {
            let mut b = self.root(*self.ids.get(key)?);
            if a == b {
                continue;
            }
            if self.size[b] > self.size[a] {
                std::mem::swap(&mut a, &mut b);
            }
            self.parent[b] = a;
            self.size[a] += self.size[b];
        }
        Some(self.size[a] - 1)
    }
}

/// None means that the ordered list can't be built one model at a time.
/// The estimate is for path selection only. Every SQL operation still runs.
#[pyfunction]
pub fn create_cost(existing: Vec<Row>, additions: Vec<Row>) -> Option<usize> {
    let mut graph = Components::default();
    let mut pending = Vec::with_capacity(existing.len());
    for (key, edges) in existing {
        pending.push((graph.add(key)?, edges));
    }
    for (id, edges) in pending {
        graph.connect(id, &edges)?;
    }
    let mut cost = 0_usize;
    for (key, edges) in additions {
        if edges.contains(&key) {
            return None;
        }
        let id = graph.add(key)?;
        cost = cost.saturating_add(graph.connect(id, &edges)?);
    }
    Some(cost)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn row(name: &str, targets: &[&str]) -> Row {
        let key = |name: &str| ("example".into(), name.to_owned());
        (key(name), targets.iter().map(|n| key(n)).collect())
    }

    #[test]
    fn counts_each_component_once_and_ignores_unconnected_models() {
        let existing = vec![
            row("other", &[]),
            row("book", &["author"]),
            row("author", &[]),
        ];
        let additions = vec![
            row("edition", &["book", "author"]),
            row("order", &["edition"]),
        ];
        assert_eq!(create_cost(existing, additions), Some(5));
        let mut rows = vec![row("base", &[])];
        rows.extend((0..100).map(|n| row(&n.to_string(), &["base"])));
        assert_eq!(create_cost(vec![], rows), Some(5050));
    }

    #[test]
    fn rejects_incomplete_or_ambiguous_graphs() {
        for rows in [
            vec![row("a", &["a"])],
            vec![row("a", &["b"]), row("b", &[])],
            vec![row("a", &[]), row("a", &[])],
            vec![row("a", &["missing"])],
        ] {
            assert_eq!(create_cost(vec![], rows), None);
        }
        assert_eq!(
            create_cost(vec![row("a", &["b"])], vec![row("b", &[])]),
            None
        );
        assert_eq!(create_cost(vec![row("a", &[])], vec![row("a", &[])]), None);
    }
}
