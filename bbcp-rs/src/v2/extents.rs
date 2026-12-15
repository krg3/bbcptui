//! Which parts of a file have arrived.

use std::collections::BTreeMap;

/// Non-overlapping ranges, start to end.
#[derive(Debug, Default, Clone, PartialEq, Eq)]
pub struct Extents(BTreeMap<u64, u64>);

impl Extents {
    /// Add a range and return how many of its bytes are new.
    pub fn insert(&mut self, start: u64, end: u64) -> u64 {
        if start >= end {
            return 0;
        }
        let (mut first, mut last, mut known) = (start, end, 0);
        // Merge every range that overlaps or touches this one.
        while let Some((&at, &to)) = self.0.range(..=end).next_back().filter(|(_, &to)| to >= start) {
            self.0.remove(&at);
            known += to.min(end).saturating_sub(at.max(start));
            first = first.min(at);
            last = last.max(to);
        }
        self.0.insert(first, last);
        end - start - known
    }

    /// How far the file is complete from its beginning.
    pub fn prefix(&self) -> u64 {
        self.0.get(&0).copied().unwrap_or(0)
    }

    pub fn total(&self) -> u64 {
        self.0.iter().map(|(start, end)| end - start).sum()
    }

    /// The gaps in a file of this size, as (offset, length).
    pub fn missing(&self, size: u64) -> Vec<(u64, u64)> {
        let (mut gaps, mut at) = (Vec::new(), 0);
        for (&start, &end) in &self.0 {
            if start.min(size) > at {
                gaps.push((at, start.min(size) - at));
            }
            at = at.max(end);
        }
        if at < size {
            gaps.push((at, size - at));
        }
        gaps
    }

    pub fn iter(&self) -> impl Iterator<Item = (u64, u64)> + '_ {
        self.0.iter().map(|(&start, &end)| (start, end))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn ranges_merge_and_count_once() {
        let mut extents = Extents::default();
        assert_eq!(extents.insert(10, 20), 10);
        assert_eq!(extents.insert(30, 40), 10);
        assert_eq!(extents.insert(10, 20), 0);
        assert_eq!(extents.insert(15, 35), 10);
        assert_eq!(extents.iter().collect::<Vec<_>>(), [(10, 40)]);
        assert_eq!(extents.prefix(), 0);
        assert_eq!(extents.missing(50), [(0, 10), (40, 10)]);
        assert_eq!(extents.insert(0, 10), 10);
        assert_eq!((extents.prefix(), extents.total()), (40, 40));
        assert_eq!(extents.insert(5, 5), 0);
        assert!(extents.missing(40).is_empty() && extents.missing(30).is_empty());
    }

    /// Compare against a plain array for many pseudo-random ranges.
    #[test]
    fn matches_a_simple_model() {
        let (mut extents, mut model, mut state) = (Extents::default(), [false; 200], 12345u64);
        for _ in 0..500 {
            state = state.wrapping_mul(6364136223846793005).wrapping_add(1442695040888963407);
            let start = (state >> 33) % 190;
            let end = start + (state >> 50) % 10;
            let new = model[start as usize..end as usize].iter().filter(|&&seen| !seen).count() as u64;
            model[start as usize..end as usize].fill(true);
            assert_eq!(extents.insert(start, end), new);
            let missing: u64 = extents.missing(200).iter().map(|gap| gap.1).sum();
            assert_eq!(missing, model.iter().filter(|&&seen| !seen).count() as u64);
        }
    }
}
