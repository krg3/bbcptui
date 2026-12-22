//! Finds the number of streams that moves data fastest.
//!
//! It starts by doubling the streams while that clearly helps. From then on it
//! keeps trying a few more or a few less for some rounds, and keeps a change
//! if the rate justifies it. Fewer streams win a tie, because they are fairer
//! to other traffic. Steps get smaller while trials fail, so that it settles
//! near the best number, and larger while they succeed, so that it follows a
//! link that changes. Trials that do not help become rarer.

/// Fewest and most rounds a rate is measured for, after one round to settle.
const TRIAL: usize = 3;
const LONGEST_TRIAL: usize = 10;
const SHORTEST_WAIT: usize = 3;
const LONGEST_WAIT: usize = 24;
/// A larger share of time without data to send means that the network is not
/// what limits the copy, so the rate says nothing about the streams.
const STARVED: f64 = 0.3;
/// The largest and smallest step of a trial, as a share of the streams.
const LARGEST_STEP: f64 = 0.5;
const SMALLEST_STEP: f64 = 0.08;

#[derive(Debug, Clone, Copy, PartialEq)]
enum Phase {
    /// Doubling. Holds the rate before the last step.
    Start { before: f64 },
    Steady { wait: usize },
    Trial { from: usize, before: f64 },
}

#[derive(Debug)]
pub struct Tuner {
    most: usize,
    streams: usize,
    phase: Phase,
    settling: bool,
    rates: Vec<f64>,
    /// Rounds in a row in which almost nothing arrived.
    outage: usize,
    patience: usize,
    upward: bool,
    step: f64,
}

fn mean(rates: &[f64]) -> f64 {
    rates.iter().sum::<f64>() / rates.len().max(1) as f64
}

/// Rounds needed for a useful average. Unsteady rates need more.
fn rounds_needed(rates: &[f64]) -> usize {
    let average = mean(rates);
    if rates.len() < TRIAL || average <= 0.0 {
        return TRIAL;
    }
    let variance = mean(&rates.iter().map(|rate| (rate / average - 1.0).powi(2)).collect::<Vec<_>>());
    ((variance * 25.0) as usize).clamp(TRIAL, LONGEST_TRIAL)
}

impl Tuner {
    pub fn new(first: usize, most: usize) -> Tuner {
        Tuner {
            most, streams: first.clamp(1, most), phase: Phase::Start { before: 0.0 }, settling: true,
            rates: Vec::new(), outage: 0, patience: SHORTEST_WAIT, upward: false, step: LARGEST_STEP,
        }
    }

    pub fn streams(&self) -> usize {
        self.streams
    }

    fn change(&mut self, streams: usize, phase: Phase) {
        self.settling = streams != self.streams;
        self.streams = streams;
        self.phase = phase;
        self.rates.clear();
    }

    /// Take the rate of one round, and the share of time the streams had
    /// nothing to send. Returns the number of streams for the next round.
    pub fn round(&mut self, rate: f64, starved: f64) -> usize {
        if starved > STARVED {
            // Drop a trial that cannot be judged.
            let streams = if let Phase::Trial { from, .. } = self.phase { from.min(self.streams) } else { self.streams };
            self.change(streams, Phase::Steady { wait: self.patience });
            return self.streams;
        }
        if std::mem::take(&mut self.settling) {
            return self.streams;
        }
        // When the whole path stalls for a moment, the streams are not to
        // blame. If it lasts, they might be.
        if self.outage < 4 && !self.rates.is_empty() && rate < mean(&self.rates) * 0.1 {
            self.outage += 1;
            return self.streams;
        }
        self.outage = 0;
        self.rates.push(rate);
        match self.phase {
            Phase::Start { before } => {
                let grew = rate > before * 1.15;
                if grew && self.streams < self.most {
                    self.change((self.streams * 2).min(self.most), Phase::Start { before: rate });
                } else if grew || self.rates.len() >= 2 {
                    // The last doubling did not pay unless the rate grew.
                    let streams = if grew { self.streams } else { (self.streams / 2).max(1) };
                    self.change(streams, Phase::Steady { wait: self.patience });
                }
            }
            Phase::Steady { wait } if self.rates.len() >= wait.max(rounds_needed(&self.rates)) => {
                let before = mean(&self.rates[self.rates.len().saturating_sub(LONGEST_TRIAL)..]);
                // Alternate, unless already at one end.
                self.upward = if self.streams == self.most { false } else { !self.upward || self.streams == 1 };
                // At least one stream more or less.
                let change = ((self.streams as f64 * self.step).round() as usize).max(1);
                let streams = if self.upward {
                    (self.streams + change).min(self.most)
                } else {
                    self.streams.saturating_sub(change).max(1)
                };
                if streams == self.streams {
                    self.rates.clear();
                } else {
                    self.change(streams, Phase::Trial { from: self.streams, before });
                }
            }
            Phase::Steady { .. } => {}
            Phase::Trial { from, before } if self.rates.len() >= rounds_needed(&self.rates) => {
                let rate = mean(&self.rates);
                let keep = if self.streams > from { rate > before * 1.06 } else { rate > before * 0.98 };
                if keep {
                    self.patience = SHORTEST_WAIT;
                    self.step = (self.step * 1.5).min(LARGEST_STEP);
                    // Try the same direction again next time.
                    self.upward = !self.upward;
                } else {
                    self.patience = (self.patience * 2).min(LONGEST_WAIT);
                    self.step = (self.step * 0.7).max(SMALLEST_STEP);
                }
                let streams = if keep { self.streams } else { from };
                self.change(streams, Phase::Steady { wait: self.patience });
            }
            Phase::Trial { .. } => {}
        }
        self.streams
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Run against a model of a link and return the average streams and the
    /// average rate over the second half.
    fn simulate(rounds: usize, noise: f64, most: usize, rate: impl Fn(f64) -> f64) -> (f64, f64) {
        let (mut tuner, mut state) = (Tuner::new(8, most), 99u64);
        let (mut streams, mut rates) = (Vec::new(), Vec::new());
        for round in 0..rounds {
            state = state.wrapping_mul(6364136223846793005).wrapping_add(1442695040888963407);
            let jitter = 1.0 + noise * ((state >> 33) as f64 / (1u64 << 31) as f64 * 2.0 - 1.0);
            let now = tuner.streams() as f64;
            assert!((1.0..=most as f64).contains(&now));
            tuner.round(rate(now) * jitter, 0.0);
            if round >= rounds / 2 {
                streams.push(now);
                rates.push(rate(now));
            }
        }
        (mean(&streams), mean(&rates))
    }

    #[test]
    fn lossy_links_get_many_streams() {
        // Loss holds each stream to the same rate, up to a distant limit.
        for noise in [0.2, 0.6] {
            let (streams, rate) = simulate(600, noise, 64, |n| n.min(50.0));
            assert!(rate > 38.0, "noise {noise}: {streams} streams, rate {rate}");
        }
        let (streams, _) = simulate(200, 0.0, 32, |n| n);
        assert!(streams > 28.0, "{streams}");
    }

    #[test]
    fn clean_links_get_few_streams() {
        let (streams, rate) = simulate(600, 0.02, 64, |_| 100.0);
        assert!(streams < 5.0 && rate == 100.0, "{streams}");
    }

    #[test]
    fn harmful_streams_are_removed() {
        let (streams, _) = simulate(600, 0.05, 64, |n| 100.0 - n);
        assert!(streams < 8.0, "{streams}");
    }

    /// Like `simulate`, from a given start, with a link that can change. Returns
    /// the streams of every round.
    fn follow(rounds: usize, first: usize, most: usize, rate: impl Fn(usize, f64) -> f64) -> Vec<usize> {
        let (mut tuner, mut state) = (Tuner::new(first, most), 7u64);
        (0..rounds).map(|round| {
            state = state.wrapping_mul(6364136223846793005).wrapping_add(1442695040888963407);
            let jitter = 1.0 + 0.1 * ((state >> 33) as f64 / (1u64 << 31) as f64 * 2.0 - 1.0);
            let now = tuner.streams();
            tuner.round(rate(round, now as f64) * jitter, 0.0);
            now
        }).collect()
    }

    fn average(streams: &[usize]) -> f64 {
        streams.iter().sum::<usize>() as f64 / streams.len() as f64
    }

    /// Each stream adds speed up to a point, and more than that loses some.
    fn peak(best: f64) -> impl Fn(f64) -> f64 {
        move |n: f64| if n <= best { n } else { best - (n - best) * 0.3 }
    }

    #[test]
    fn a_distant_link_can_get_more_than_it_starts_with() {
        // The source starts with 32 streams on a long path.
        let streams = follow(600, 32, 64, |_, n| peak(52.0)(n));
        let late = average(&streams[300..]);
        assert!(late > 42.0, "{late}");
    }

    #[test]
    fn the_number_follows_a_changing_link() {
        // Others start to use the link halfway, and leave room for fewer streams.
        let streams = follow(1200, 16, 64, |round, n| if round < 600 { peak(40.0)(n) } else { peak(12.0)(n) });
        let (before, after) = (average(&streams[400..600]), average(&streams[1000..]));
        assert!(before > 30.0 && after < 18.0, "{before} {after}");
        // And the other way.
        let streams = follow(1200, 16, 64, |round, n| if round < 600 { peak(10.0)(n) } else { peak(48.0)(n) });
        let (before, after) = (average(&streams[400..600]), average(&streams[1000..]));
        assert!(before < 16.0 && after > 36.0, "{before} {after}");
    }

    #[test]
    fn it_keeps_trying_other_numbers() {
        let streams = follow(1200, 16, 64, |_, n| peak(30.0)(n));
        let changes = streams[600..].windows(2).filter(|pair| pair[0] != pair[1]).count();
        assert!(changes >= 4, "{changes} changes");
    }

    #[test]
    fn a_starved_copy_is_left_alone() {
        let mut tuner = Tuner::new(8, 64);
        for _ in 0..50 {
            assert_eq!(tuner.round(5.0, 0.9), 8);
        }
    }
}
