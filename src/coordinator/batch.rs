//! Split only at a worker-acknowledged pause. Whole files take priority.
use std::collections::{HashMap, HashSet};
use std::io::Write;
use std::sync::atomic::Ordering;
use std::time::{Duration, Instant};

use burst_runtime::{worker_id, WorkerEvent, WorkerPool};
use burst_scheduler::transfer::BatchTransfer;
use serde_json::Value;

use super::Run;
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

/// One worker's contiguous share of a file.
pub(super) struct Part {
    pub(super) file: u64,
    // Position of its first item in the full collection.
    start: usize,
    // Another part already reported these items as collected.
    pub(super) counted: bool,
    pub(super) sample: Option<Sample>,
}

impl Part {
    pub(super) fn whole(file: u64) -> Self {
        Self {
            file,
            start: 0,
            counted: false,
            sample: None,
        }
    }
}

/// Shared by all parts of a file once it has been split.
pub(super) struct Split {
    // Every recipient must reproduce the entire original selection.
    nodeids: Vec<String>,
    // Each worker imports and collects a file at most once.
    collected_by: HashSet<usize>,
}

// History includes collection and reporting. Use the current selection's
// phase timings instead, so an expensive import never looks like slow tests.
#[derive(Clone, Default)]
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

    // A recipient pays for the same collection before it has its own timings.
    fn inherit(&self) -> Self {
        Self {
            overhead: self.overhead,
            ..Self::default()
        }
    }

    /// How many of the idle workers can each take an equal share.
    fn recipients(&self, remaining: usize, idle: usize) -> usize {
        if self.completed < 4 || remaining < 4 {
            return 0;
        }
        // Lower median rejects a single slow item. Every recipient must take
        // enough work to pay for itself. Require headroom for a slower import
        // and charge one extra worst-case setup/teardown even for local
        // fixtures. Recipients collect concurrently, so costs don't add up.
        let mut recent = self.recent;
        recent.sort_unstable();
        let typical = recent[1];
        let cost = self.overhead.saturating_add(self.peak_fixture);
        if typical < Duration::from_millis(1) {
            return 0;
        }
        (1..=idle.min(remaining / 2))
            .rev()
            .find(|count| {
                let share = typical.saturating_mul((remaining / (count + 1)) as u32);
                share >= Duration::from_millis(50) && share > cost.saturating_mul(2)
            })
            .unwrap_or(0)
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
    // second donor while this one waits for its peers to collect.
    fn batch_replies(
        &mut self,
        pool: &mut WorkerPool,
        expected: &[usize],
        out: &mut impl Write,
    ) -> Result<Vec<WorkerEvent>> {
        let deadline = Instant::now() + ACK_TIMEOUT;
        let mut replies = HashMap::new();
        while replies.len() < expected.len() {
            match next(pool, Some(deadline))? {
                (worker, event) if expected.contains(&worker) => {
                    if replies.insert(worker, event).is_some() {
                        return Err("unexpected event before batch start".into());
                    }
                }
                (worker, WorkerEvent::Checkpoint { task_id, completed }) => {
                    pool.continue_batch(worker, task_id, completed)?;
                }
                (worker, event) => self.handle(worker, event, out)?,
            }
        }
        Ok(expected
            .iter()
            .filter_map(|worker| replies.remove(worker))
            .collect())
    }

    fn batch_reply(
        &mut self,
        pool: &mut WorkerPool,
        expected: usize,
        out: &mut impl Write,
    ) -> Result<WorkerEvent> {
        let mut replies = self.batch_replies(pool, &[expected], out)?;
        replies.pop().ok_or_else(|| "missing batch reply".into())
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
        self.transfer(pool, (donor, id), &[recipient], nodeids, 0, out)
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
        let part = self.parts.get(&id).ok_or("unknown donor")?;
        let sample = part.sample.as_ref().ok_or("missing batch sample")?;
        let active = &self.running[&part.file];
        let eligible = |worker: &usize| {
            !self.unavailable.contains(worker)
                && active
                    .split
                    .as_ref()
                    .is_none_or(|split| !split.collected_by.contains(worker))
        };
        let idle = self.idle.iter().copied().filter(eligible);
        let mut recipients = idle.collect::<Vec<_>>();
        // Leave a fair share of the idle workers to the other running tasks.
        let share = recipients.len().div_ceil(self.parts.len());
        recipients.truncate(sample.recipients(nodeids.len() - completed, share));
        if recipients.is_empty() {
            pool.continue_batch(donor, id, completed)?;
            return Ok(());
        }
        active.file.validate()?;
        self.idle.retain(|worker| !recipients.contains(worker));
        let nodeids = nodeids.to_vec();
        self.transfer(pool, (donor, id), &recipients, nodeids, completed, out)
    }

    /// Divide the donor's unstarted items evenly. It keeps the first share.
    fn transfer(
        &mut self,
        pool: &mut WorkerPool,
        (donor, id): (usize, u64),
        recipients: &[usize],
        nodeids: Vec<String>,
        completed: usize,
        out: &mut impl Write,
    ) -> Result<()> {
        let part = &self.parts[&id];
        let (file_id, start) = (part.file, part.start);
        let counted = part.counted || completed > 0;
        let sample = part.sample.as_ref().map(Sample::inherit);
        let remaining = nodeids.len() - completed;
        let shares = recipients.len() + 1;
        let cut = |i: usize| nodeids.len() - remaining * (shares - i) / shares;

        // Release from the end, so that each batch is the donor's exact suffix.
        let mut transfers = Vec::new();
        for (i, &recipient) in recipients.iter().enumerate().rev() {
            let range = cut(i + 1)..cut(i + 2);
            let batch = nodeids[range.clone()].to_vec();
            let peer_id = self.next_id;
            self.next_id += 1;
            let mut transfer = BatchTransfer::new(peer_id, donor, recipient, batch.clone())?;
            transfer.release(donor)?;
            pool.release_batch(donor, id, peer_id, recipient, batch)?;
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
            transfers.push((peer_id, range, transfer));
        }
        transfers.reverse();

        let active = self
            .running
            .get_mut(&file_id)
            .ok_or("lost batch assignment")?;
        active.file.validate()?;
        let path = active.file.args[0].clone();
        // The first donor still holds the full selection.
        let split = active.split.get_or_insert_with(|| Split {
            nodeids: nodeids.clone(),
            collected_by: HashSet::from([donor]),
        });
        split.collected_by.extend(recipients);
        for (&recipient, (peer_id, range, _)) in recipients.iter().zip(&transfers) {
            let take = (start + range.start, start + range.end);
            pool.prepare_batch(recipient, *peer_id, path.clone(), Some(take))?;
        }
        let replies = self.batch_replies(pool, recipients, out)?;
        let active = self.running.get(&file_id).ok_or("lost batch assignment")?;
        let split = active.split.as_ref().ok_or("lost batch selection")?;
        for ((&recipient, (_, range, transfer)), reply) in
            recipients.iter().zip(&mut transfers).zip(replies)
        {
            let WorkerEvent::Prepared {
                nodeids: other,
                splittable: true,
                ..
            } = reply
            else {
                return Err("recipient cannot split this collection".into());
            };
            if other != split.nodeids {
                return Err("recipient collection differs from donor".into());
            }
            transfer.start(recipient, &other[start + range.start..start + range.end])?;
        }
        active.file.validate()?;
        if INTERRUPTED.load(Ordering::Relaxed) {
            return Err("interrupted before batch start".into());
        }
        pool.start_batch(donor, id, nodeids[..cut(1)].to_vec())?;
        for (&recipient, (peer_id, range, _)) in recipients.iter().zip(transfers) {
            if self.trace {
                eprintln!(
                    "burst: {} released {} items to {} (transfer {peer_id}, {completed} completed): {path}",
                    worker_id(donor),
                    range.len(),
                    worker_id(recipient)
                );
            }
            self.parts.insert(
                peer_id,
                Part {
                    file: file_id,
                    start: start + range.start,
                    counted,
                    sample: sample.clone(),
                },
            );
            pool.start_batch(recipient, peer_id, nodeids[range].to_vec())?;
        }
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
        assert_eq!(cheap_import.recipients(40, 1), 1);
        assert_eq!(cheap_import.recipients(8, 1), 0);
        assert_eq!(slow_import.recipients(40, 1), 0);
        assert_eq!(slow_import.recipients(200, 1), 1);
        assert_eq!(large_manifest.recipients(40, 1), 0);
    }

    #[test]
    fn discounts_outliers_and_reserves_for_fixture_setup_and_teardown() {
        let mut sample = Sample::new(Duration::ZERO, &[]);
        item(&mut sample, 0.0, 1.0, 0.0);
        for _ in 0..3 {
            item(&mut sample, 0.0, 0.0001, 0.0);
        }
        assert_eq!(sample.recipients(10_000, 1), 0);
        for _ in 0..4 {
            item(&mut sample, 0.002, 0.006, 0.002);
        }
        assert_eq!(sample.recipients(40, 1), 1);
        item(&mut sample, 0.06, 0.0, 0.06);
        assert_eq!(sample.recipients(40, 1), 0);
        assert_eq!(sample.recipients(100, 1), 1);
    }

    #[test]
    fn every_recipient_needs_a_worthwhile_share() {
        let mut sample = Sample::new(Duration::from_millis(5), &[]);
        assert_eq!(sample.recipients(400, 15), 0); // No timings yet.
        for _ in 0..4 {
            item(&mut sample, 0.0, 0.010, 0.0);
        }
        // Shares must reach 50 ms, or five items here.
        assert_eq!(sample.recipients(400, 15), 15);
        assert_eq!(sample.recipients(400, 0), 0);
        assert_eq!(sample.recipients(40, 15), 7);
        assert_eq!(sample.recipients(9, 15), 0);
        // A recipient waits for its own timings, but keeps the import cost.
        let mut peer = sample.inherit();
        assert_eq!(peer.recipients(400, 15), 0);
        for _ in 0..4 {
            item(&mut peer, 0.0, 0.010, 0.0);
        }
        assert_eq!(peer.recipients(40, 15), 7);
    }
}
