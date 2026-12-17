//! Split only at a worker-acknowledged pause. Whole files take priority.
use std::collections::HashSet;
use std::io::Write;
use std::sync::atomic::Ordering;
use std::time::{Duration, Instant};

use burst_runtime::{worker_id, WorkerEvent, WorkerPool};
use burst_scheduler::transfer::BatchTransfer;
use serde_json::Value;

use super::{Progress, Run};
use crate::{Result, INTERRUPTED};

const ACK_TIMEOUT: Duration = Duration::from_secs(60);

#[derive(Clone, Copy, PartialEq)]
pub(super) enum Mode {
    Whole,
    Adaptive,
    Eager,
}

impl Mode {
    pub(super) fn configured(workers: usize) -> Self {
        match std::env::var("PYTEST_BURST_SPLIT").as_deref() {
            _ if workers < 2 => Self::Whole,
            Ok("0") => Self::Whole,
            Ok("1") => Self::Eager,
            _ => Self::Adaptive,
        }
    }

    pub(super) fn for_dispatch(self, single: bool) -> Self {
        match self {
            Self::Eager if !single => Self::Adaptive,
            _ => self,
        }
    }
}

// History includes collection and reporting. Use the current selection's
// phase timings instead, so an expensive import never looks like slow tests.
#[derive(Default)]
pub(super) struct Sample {
    overhead: Duration,
    peak_fixture: Duration,
    fixture: Duration,
    call: Duration,
    recent: [Duration; 4],
    completed: usize,
}

impl Sample {
    pub(super) fn new(collection: Duration, nodeids: &[String]) -> Self {
        // Budget 10ms for the handshake plus the manifest at 50 MB/s.
        let bytes = nodeids.iter().map(|s| s.len() as u64).sum::<u64>();
        Self {
            overhead: collection + Duration::from_millis(10) + Duration::from_nanos(bytes * 20),
            ..Self::default()
        }
    }

    pub(super) fn observe(&mut self, data: &Value) {
        let elapsed = data["duration"]
            .as_f64()
            .and_then(|s| Duration::try_from_secs_f64(s).ok())
            .unwrap_or_default();
        match data["when"].as_str() {
            Some("setup") => {
                self.fixture = elapsed;
                self.call = Duration::ZERO;
            }
            Some("call") => self.call = elapsed,
            Some("teardown") => {
                let fixture = self.fixture.saturating_add(elapsed);
                self.peak_fixture = self.peak_fixture.max(fixture);
                self.recent[self.completed % 4] = fixture.saturating_add(self.call);
                self.completed += 1;
            }
            _ => {}
        }
    }

    fn worthwhile(&self, remaining: usize) -> bool {
        if self.completed < 4 || remaining < 4 {
            return false;
        }
        // Lower median rejects a single slow item. Only half the remaining
        // work can be saved. Require headroom for a slower second import and
        // charge one extra worst-case setup/teardown even for local fixtures.
        let mut recent = self.recent;
        recent.sort_unstable();
        let typical = recent[1];
        let saving = typical.saturating_mul((remaining / 2) as u32);
        let cost = self.overhead.saturating_add(self.peak_fixture);
        typical >= Duration::from_millis(1)
            && saving >= Duration::from_millis(50)
            && saving > cost.saturating_mul(2)
    }
}

fn next(pool: &mut WorkerPool, deadline: Option<Instant>) -> Result<(usize, WorkerEvent)> {
    loop {
        if INTERRUPTED.load(Ordering::Relaxed) {
            return Err("interrupted during batch handoff".into());
        }
        if deadline.is_some_and(|t| Instant::now() >= t) {
            return Err("batch acknowledgement timed out".into());
        }
        if let Some(event) = pool.recv_timeout(Duration::from_millis(50))? {
            return Ok(event);
        }
    }
}

impl Run {
    // Only negotiate after discovery and whole-file dispatch have drained.
    // Keep forwarding unrelated reports. Never nest handshakes or strand a
    // second donor while this one waits for its peer to collect.
    fn batch_reply(
        &mut self,
        pool: &mut WorkerPool,
        expected: usize,
        out: &mut impl Write,
    ) -> Result<WorkerEvent> {
        let deadline = Instant::now() + ACK_TIMEOUT;
        loop {
            match next(pool, Some(deadline))? {
                (worker, event) if worker == expected => return Ok(event),
                (worker, WorkerEvent::Checkpoint { task_id, completed }) => {
                    pool.continue_batch(worker, task_id, completed)?;
                }
                (worker, event) => self.handle(worker, event, out)?,
            }
        }
    }

    // Preserve the explicit one-file, pre-setup split for callers that know
    // their tests are expensive, including tests that depend on early overlap.
    pub(super) fn dispatch_batch(
        &mut self,
        pool: &mut WorkerPool,
        donor: usize,
        id: u64,
        path: String,
        out: &mut impl Write,
    ) -> Result<()> {
        pool.prepare_batch(donor, id, path, None)?;
        let WorkerEvent::Prepared {
            nodeids,
            splittable,
            ..
        } = self.batch_reply(pool, donor, out)?
        else {
            return Err("missing donor selection".into());
        };
        self.running[&id].file.validate()?;
        if !splittable || nodeids.len() < 64 {
            pool.start_batch(donor, id, nodeids)?;
            return Ok(());
        }
        if nodeids.iter().any(String::is_empty)
            || nodeids.iter().collect::<HashSet<_>>().len() != nodeids.len()
        {
            return Err("ambiguous batch selection".into());
        }
        let recipient = match self.idle.pop_front() {
            Some(worker) => worker,
            None => {
                let (worker, WorkerEvent::Ready) = next(pool, None)? else {
                    return Err("expected idle recipient".into());
                };
                worker
            }
        };
        self.transfer(pool, id, recipient, nodeids, 0, out)
    }

    pub(super) fn checkpoint(
        &mut self,
        pool: &mut WorkerPool,
        donor: usize,
        id: u64,
        completed: usize,
        out: &mut impl Write,
    ) -> Result<()> {
        let nodeids = pool.checkpoint(donor, id)?;
        let active = self.running.get(&id).ok_or("unknown donor")?;
        let Progress::Sampling(sample) = &active.progress else {
            return Err("missing batch sample".into());
        };
        let remaining = nodeids.len() - completed;
        if sample.worthwhile(remaining) {
            if let Some(i) = self.idle.iter().position(|w| !self.unavailable.contains(w)) {
                let recipient = self.idle.remove(i).unwrap();
                active.file.validate()?;
                let nodeids = nodeids.to_vec();
                return self.transfer(pool, id, recipient, nodeids, completed, out);
            }
        }
        pool.continue_batch(donor, id, completed)?;
        Ok(())
    }

    fn transfer(
        &mut self,
        pool: &mut WorkerPool,
        id: u64,
        recipient: usize,
        nodeids: Vec<String>,
        completed: usize,
        out: &mut impl Write,
    ) -> Result<()> {
        let donor = self.running[&id].owner;
        let peer_id = self.next_id;
        self.next_id += 1;
        let cut = nodeids.len() - (nodeids.len() - completed) / 2;
        let mut transfer = BatchTransfer::new(peer_id, donor, recipient, nodeids[cut..].to_vec())?;
        transfer.release(donor)?;
        pool.release_batch(donor, id, peer_id, recipient, nodeids[cut..].to_vec())?;
        let WorkerEvent::Released {
            transfer_id,
            recipient: target,
            nodeids: removed,
            ..
        } = self.batch_reply(pool, donor, out)?
        else {
            return Err("missing batch release".into());
        };
        transfer.acknowledge_removal(transfer_id, donor, target, &removed)?;

        let file = &self.running[&id].file;
        file.validate()?;
        let path = file.args[0].clone();
        pool.prepare_batch(recipient, peer_id, path.clone(), Some(cut))?;
        let WorkerEvent::Prepared {
            nodeids: other,
            splittable: true,
            ..
        } = self.batch_reply(pool, recipient, out)?
        else {
            return Err("recipient cannot split this collection".into());
        };
        if other != nodeids {
            return Err("recipient collection differs from donor".into());
        }
        let active = self.running.get_mut(&id).ok_or("lost batch assignment")?;
        active.file.validate()?;
        if INTERRUPTED.load(Ordering::Relaxed) {
            return Err("interrupted before batch start".into());
        }
        transfer.start(recipient, &other[cut..])?;
        self.peers.insert(peer_id, id);
        active.progress = Progress::Split {
            counted: completed > 0,
            both_running: true,
        };
        if self.trace {
            eprintln!(
                "burst: {} released {} items to {} (transfer {peer_id}, {completed} completed): {path}",
                worker_id(donor),
                removed.len(),
                worker_id(recipient)
            );
        }
        pool.start_batch(donor, id, nodeids[..cut].to_vec())?;
        pool.start_batch(recipient, peer_id, removed)?;
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn item(sample: &mut Sample, setup: f64, call: f64, teardown: f64) {
        for (when, duration) in [("setup", setup), ("call", call), ("teardown", teardown)] {
            sample.observe(&json!({"when": when, "duration": duration}));
        }
    }

    #[test]
    fn weighs_only_the_transferable_tail_against_collection_and_ipc() {
        let mut cheap_import = Sample::new(Duration::from_millis(5), &[]);
        let mut slow_import = Sample::new(Duration::from_millis(250), &[]);
        let mut large_manifest = Sample::new(Duration::ZERO, &["x".repeat(5_000_000)]);
        for sample in [&mut cheap_import, &mut slow_import, &mut large_manifest] {
            for _ in 0..4 {
                item(sample, 0.0, 0.010, 0.0);
            }
        }
        assert!(cheap_import.worthwhile(40));
        assert!(!cheap_import.worthwhile(8));
        assert!(!slow_import.worthwhile(40));
        assert!(slow_import.worthwhile(200));
        assert!(!large_manifest.worthwhile(40));
    }

    #[test]
    fn discounts_outliers_and_reserves_for_fixture_setup_and_teardown() {
        let mut sample = Sample::new(Duration::ZERO, &[]);
        item(&mut sample, 0.0, 1.0, 0.0);
        for _ in 0..3 {
            item(&mut sample, 0.0, 0.0001, 0.0);
        }
        assert!(!sample.worthwhile(10_000));
        for _ in 0..4 {
            item(&mut sample, 0.002, 0.006, 0.002);
        }
        assert!(sample.worthwhile(40));
        item(&mut sample, 0.06, 0.0, 0.06);
        assert!(!sample.worthwhile(40));
        assert!(sample.worthwhile(100));
    }
}
