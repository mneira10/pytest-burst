//! Explicit placement modes collect once on every worker. The coordinator
//! owns all unstarted units and never sends a partial unit to a worker.

use std::collections::{HashMap, HashSet};
use std::io::Write;
use std::sync::atomic::Ordering;
use std::sync::mpsc::Receiver;
use std::time::{Duration, Instant};

use burst_runtime::{worker_id, ControllerRequest, ControllerResponse, WorkerEvent, WorkerPool};
use burst_scheduler::{Assignment, Scheduler};

use super::{CANCEL_GRACE, SHUTDOWN_TIMEOUT};
use crate::history::loadfile::{self, Sources, Timings};
use crate::{outcome, send, Result, INTERRUPTED};

type Manifest = Vec<(String, Option<String>)>;
const POLL: Duration = Duration::from_millis(50);
// Amortize a checkpoint round trip over at least this many protocols.
const DEFER_LOOKAHEAD_AT: usize = 8;

pub(super) fn run(request: ControllerRequest, out: &mut impl Write) -> Result<i32> {
    let pending = loadfile::prefetch(&request);
    let mut pool = WorkerPool::spawn(&request)?;
    let result = drive(&request, &mut pool, out, pending);
    if INTERRUPTED.load(Ordering::Relaxed) || result.is_err() {
        // Never requeue work or request fallback, even on a partial write.
        let _ = pool.cancel(CANCEL_GRACE);
        if INTERRUPTED.load(Ordering::Relaxed) {
            return Ok(outcome::INTERRUPTED);
        }
    } else {
        pool.shutdown(SHUTDOWN_TIMEOUT)?;
    }
    let (status, timings) = result?;
    if status == 0 && !INTERRUPTED.load(Ordering::Relaxed) {
        if let Some(timings) = timings {
            timings.save();
        }
    }
    Ok(status)
}

fn forward(out: &mut impl Write, worker: usize, event: WorkerEvent) -> Result<()> {
    send(
        out,
        ControllerResponse::Worker {
            worker_id: worker_id(worker),
            event,
        },
    )
}

fn drive(
    request: &ControllerRequest,
    pool: &mut WorkerPool,
    out: &mut impl Write,
    pending: Option<Receiver<Sources>>,
) -> Result<(i32, Option<Timings>)> {
    let mut manifest = None;
    let mut mismatch = None;
    let mut reports = HashSet::new();
    let mut diagnostics = HashSet::new();
    let mut usage_error = vec![false; request.workers];
    let mut selected = vec![false; request.workers];
    let mut finished = 0;
    let mut status = outcome::NO_TESTS;
    while finished < request.workers {
        if INTERRUPTED.load(Ordering::Relaxed) {
            return Ok((outcome::INTERRUPTED, None));
        }
        let Some((worker, event)) = pool.recv_timeout(POLL)? else {
            continue;
        };
        match event {
            WorkerEvent::Ready => {
                // Collection tasks count down from the top of the ID space.
                pool.collect_placement(worker, u64::MAX - worker as u64, request)?;
            }
            WorkerEvent::Placement {
                items,
                usage_errors,
                ..
            } => {
                usage_error[worker] = !usage_errors.is_empty();
                for message in usage_errors {
                    if diagnostics.insert(message.clone()) {
                        send(out, ControllerResponse::UsageError { message })?;
                    }
                }
                selected[worker] = !items.is_empty();
                if items.iter().any(|(id, key)| {
                    id.is_empty() || (request.dist != "loadgroup" && key.is_none())
                }) {
                    return Err("invalid placement manifest".into());
                }
                if let Some(expected) = &manifest {
                    if expected != &items {
                        mismatch = Some(worker);
                    }
                } else {
                    manifest = Some(items);
                }
            }
            WorkerEvent::CollectReport { ref data, .. } => {
                // Pytest emits the same module skip or collection error on
                // every worker. The pool has validated these report fields.
                if reports.insert((
                    data["nodeid"].clone(),
                    data["outcome"].clone(),
                    data["_burst_collector"].clone(),
                )) {
                    forward(out, worker, event)?;
                }
            }
            WorkerEvent::Done { exitstatus, .. } => {
                if selected[worker] != (exitstatus == 0) || (usage_error[worker] && exitstatus != 4)
                {
                    return Err("inconsistent placement collection status".into());
                }
                status = outcome::combine(status, exitstatus)?;
                finished += 1;
            }
            _ => return Err("unexpected execution during placement collection".into()),
        }
    }
    if matches!(status, 1..=4) {
        return Ok((status, None));
    }
    if let Some(worker) = mismatch {
        return Err(format!(
            "{} collected different tests or placement keys",
            worker_id(worker)
        )
        .into());
    }
    let items = manifest.ok_or("missing placement manifest")?;
    if items.is_empty() {
        return Ok((outcome::NO_TESTS, None));
    }

    // Never pause for disk I/O after collection. Take one snapshot or stay cold.
    let sources = pending.and_then(|rx| rx.try_recv().ok());
    let mut execution = Execution::new(request.workers, &items, sources)?;
    let status = execution.execute(pool, out)?;
    Ok((status, execution.timings))
}

// Partition indices, never node ID strings. Repeated IDs retain every
// occurrence and an unmarked test cannot collide with a named group.
fn units(items: &Manifest) -> Vec<Vec<usize>> {
    let mut by_key = HashMap::new();
    let mut units = Vec::<Vec<usize>>::new();
    for (index, (_, key)) in items.iter().enumerate() {
        let unit = match key {
            Some(key) => *by_key.entry(key).or_insert(units.len()),
            None => units.len(),
        };
        if unit == units.len() {
            units.push(Vec::new());
        }
        units[unit].push(index);
    }
    units.sort_by_key(|unit| std::cmp::Reverse(unit.len()));
    units
}

// With immediate reservations and at most two units per worker, slot i
// gets i + workers (if present) before any worker can finish. Pair the
// largest costs with the smallest, leaving the very largest unpaired
// when the second row is short. Keep count order for ties and small gains.
fn pair_by_duration(workers: usize, units: &mut Vec<Vec<usize>>, nanos: &[u64]) {
    let mut order = (0..units.len()).collect::<Vec<_>>();
    let peak = |order: &[usize]| {
        (0..workers)
            .map(|i| {
                let second = order.get(i + workers).map_or(0, |&j| nanos[j]);
                u128::from(nanos[order[i]]) + u128::from(second)
            })
            .max()
            .unwrap()
    };
    let cold = peak(&order);
    order.sort_by_key(|&i| std::cmp::Reverse(nanos[i]));
    order[..workers].sort_by_key(|&i| nanos[i]);
    let saving = cold.saturating_sub(peak(&order));
    if saving >= Duration::from_millis(50).as_nanos() && saving * 10 >= cold {
        *units = order
            .into_iter()
            .map(|i| std::mem::take(&mut units[i]))
            .collect();
    }
}

// pytest needs the actual next item to tear down exactly the right fixtures.
// Give each worker two scheduler slots, one active and one reserved. Both
// are exclusive claims, but only the active one has a command in flight.
// A slot is reused only after Done, so steals can take only unclaimed units.
struct Lane {
    slot: usize,
    reserved: Option<Assignment>,
    started: Instant,
}

impl Lane {
    fn other_slot(&self, workers: usize) -> usize {
        (self.slot + workers) % (2 * workers)
    }
}

struct Execution<'a> {
    items: &'a Manifest,
    units: Vec<Vec<usize>>,
    scheduler: Scheduler,
    unclaimed: usize,
    pending_lookaheads: usize,
    lanes: Vec<Lane>,
    timings: Option<Timings>,
    trace: bool,
}

#[derive(Debug, PartialEq, Eq)]
enum Lookahead {
    Immediate(Option<usize>),
    Deferred,
}

impl<'a> Execution<'a> {
    fn new(workers: usize, items: &'a Manifest, sources: Option<Sources>) -> Result<Self> {
        // A single worker satisfies every placement key. Grouping or sorting
        // would undo collection hooks that interleave files or classes.
        let mut units = if workers == 1 {
            vec![(0..items.len()).collect()]
        } else {
            units(items)
        };
        let mut scheduler = Scheduler::new(2 * workers)?;
        let mut timings = None;
        // Round-robin admission pairs slot i with i + workers. Prefer
        // pairing larger reservations with smaller active units if it
        // strictly reduces the peak. Deferred claims can still be stolen.
        if workers < units.len() && units.len() <= 2 * workers {
            // For equal short units the count heuristic is a tie, and no
            // deferred checkpoint can expose a reservation to a steal.
            let size = units[0].len();
            if size < DEFER_LOOKAHEAD_AT && units.last().unwrap().len() == size {
                timings = sources.and_then(|s| s.bind(items, &units));
                if let Some(nanos) = timings.as_ref().and_then(|t| t.estimates.as_deref()) {
                    pair_by_duration(workers, &mut units, nanos);
                }
            } else {
                let (active, reserved) = units.split_at_mut(workers);
                let peak = active[0].len() + reserved[0].len();
                if active
                    .iter()
                    .rev()
                    .zip(reserved.iter())
                    .all(|(a, b)| a.len() + b.len() < peak)
                {
                    active.sort_by_key(Vec::len);
                }
            }
        }
        for id in 0..units.len() {
            scheduler.enqueue(id as u64, None, None)?;
        }
        // Make the first claim for every worker before any lookahead.
        let mut lanes = Vec::new();
        for worker in 0..workers {
            lanes.push(Lane {
                slot: worker,
                reserved: scheduler.next(worker)?,
                started: Instant::now(),
            });
        }
        Ok(Self {
            items,
            unclaimed: units.len().saturating_sub(workers),
            pending_lookaheads: 0,
            units,
            scheduler,
            lanes,
            timings,
            trace: std::env::var_os("PYTEST_BURST_TRACE").is_some_and(|value| value == "1"),
        })
    }

    fn reserve(&mut self, worker: usize) -> Result<Option<usize>> {
        if self.unclaimed == 0 {
            return Ok(None);
        }
        let workers = self.lanes.len();
        let lane = &mut self.lanes[worker];
        let next = self
            .scheduler
            .next(lane.other_slot(workers))?
            .ok_or("missing unclaimed placement unit")?;
        lane.reserved = Some(next);
        self.unclaimed -= 1;
        Ok(Some(self.units[next.id as usize][0]))
    }

    fn activate(&mut self, worker: usize) -> Result<Option<(Assignment, Lookahead)>> {
        let Some(task) = self.lanes[worker].reserved.take() else {
            return Ok(None);
        };
        let size = self.units[task.id as usize].len();
        // A short unit can otherwise steal the last choice from a worker
        // almost at its checkpoint (e.g. files of 9, 7, 7, 7 items).
        let contested = self.unclaimed <= self.pending_lookaheads;
        let lookahead =
            if self.unclaimed > 0 && (size >= DEFER_LOOKAHEAD_AT || size > 1 && contested) {
                self.pending_lookaheads += 1;
                Lookahead::Deferred
            } else {
                Lookahead::Immediate(self.reserve(worker)?)
            };
        Ok(Some((task, lookahead)))
    }

    fn checkpoint(&mut self, worker: usize) -> Result<Option<usize>> {
        self.pending_lookaheads -= 1;
        self.reserve(worker)
    }

    fn finish(&mut self, worker: usize, id: u64) -> Result<()> {
        let workers = self.lanes.len();
        let lane = &mut self.lanes[worker];
        let elapsed = lane.started.elapsed();
        self.scheduler.finish(lane.slot, id, elapsed)?;
        if let Some(timings) = &mut self.timings {
            timings.finish(self.units[id as usize][0], elapsed);
        }
        lane.slot = lane.other_slot(workers);
        Ok(())
    }

    fn dispatch(&mut self, worker: usize, pool: &mut WorkerPool) -> Result<()> {
        let workers = self.lanes.len();
        let Some((Assignment { id, stolen_from }, lookahead)) = self.activate(worker)? else {
            return Ok(());
        };
        let indices = self.units[id as usize].clone();
        if self.trace {
            let first = &self.items[indices[0]].0;
            let owner = worker_id(worker);
            match stolen_from.map(|slot| slot % workers) {
                Some(donor) if donor != worker => {
                    eprintln!(
                        "burst: {owner} stole task {id} from {}: {first}",
                        worker_id(donor)
                    );
                }
                _ => eprintln!("burst: {owner} took task {id}: {first}"),
            }
        }
        self.lanes[worker].started = Instant::now();
        match lookahead {
            Lookahead::Deferred => pool.run_placement_deferred(worker, id, indices)?,
            Lookahead::Immediate(next) => pool.run_placement(worker, id, indices, next)?,
        }
        Ok(())
    }

    fn execute(&mut self, pool: &mut WorkerPool, out: &mut impl Write) -> Result<i32> {
        let workers = self.lanes.len();
        for worker in 0..workers {
            if INTERRUPTED.load(Ordering::Relaxed) {
                return Ok(outcome::INTERRUPTED);
            }
            self.dispatch(worker, pool)?;
        }
        let mut status = outcome::NO_TESTS;
        while !self.scheduler.is_complete() {
            if INTERRUPTED.load(Ordering::Relaxed) {
                return Ok(outcome::INTERRUPTED);
            }
            let Some((worker, event)) = pool.recv_timeout(POLL)? else {
                continue;
            };
            match &event {
                WorkerEvent::Collected { task_id, nodeids } => {
                    let expected = self.units[*task_id as usize]
                        .iter()
                        .map(|&i| &self.items[i].0);
                    if !expected.eq(nodeids) {
                        return Err(format!(
                            "{} acknowledged the wrong placement unit",
                            worker_id(worker)
                        )
                        .into());
                    }
                }
                WorkerEvent::Report { .. } => {}
                WorkerEvent::Checkpoint { task_id, .. } => {
                    if INTERRUPTED.load(Ordering::Relaxed) {
                        return Ok(outcome::INTERRUPTED);
                    }
                    // Only the final protocol needs a cross-unit nextitem.
                    // Commit this claim before replying, even on write failure.
                    let next_index = self.checkpoint(worker)?;
                    pool.placement_lookahead(worker, *task_id, next_index)?;
                    continue;
                }
                WorkerEvent::Done {
                    task_id,
                    exitstatus,
                    ..
                } => {
                    self.finish(worker, *task_id)?;
                    status = outcome::combine(status, *exitstatus)?;
                }
                _ => return Err("unexpected event during placement execution".into()),
            }
            let done = matches!(event, WorkerEvent::Done { .. });
            forward(out, worker, event)?;
            if done && !INTERRUPTED.load(Ordering::Relaxed) {
                self.dispatch(worker, pool)?;
            }
        }
        Ok(status)
    }
}

#[cfg(test)]
mod tests {
    use super::{pair_by_duration, units, Execution, Lookahead::*, Manifest};

    #[test]
    fn preserves_occurrences_and_separates_unmarked_items_from_named_groups() {
        let items = vec![
            ("test".into(), None),
            ("test".into(), Some("test".into())),
            ("test".into(), None),
            ("other".into(), Some("other".into())),
            ("test".into(), Some("test".into())),
        ];
        assert_eq!(units(&items), [vec![1, 4], vec![0], vec![2], vec![3]]);
    }

    fn manifest(sizes: &[usize]) -> Manifest {
        let mut items = Manifest::new();
        for (name, &size) in ('a'..).zip(sizes) {
            items.extend((0..size).map(|i| (format!("{name}::{i}"), Some(name.to_string()))));
        }
        items
    }

    // Resolve checkpoints in slot order to check preferred pairs before steals.
    fn initial_claims(workers: usize, sizes: &[usize]) -> Vec<String> {
        let items = manifest(sizes);
        let mut run = Execution::new(workers, &items, None).unwrap();
        (0..workers)
            .map(|worker| {
                let (task, lookahead) = run.activate(worker).unwrap().unwrap();
                if lookahead == Deferred {
                    run.checkpoint(worker).unwrap();
                }
                [Some(task), run.lanes[worker].reserved]
                    .into_iter()
                    .flatten()
                    .map(|task| {
                        assert_eq!(task.stolen_from, None);
                        let first = run.units[task.id as usize][0];
                        items[first].1.as_deref().unwrap()
                    })
                    .collect()
            })
            .collect()
    }

    #[test]
    fn short_unit_cannot_reserve_past_a_pending_checkpoint() {
        let items = manifest(&[9, 7, 7, 7]);
        let mut run = Execution::new(2, &items, None).unwrap();
        let (a, first) = run.activate(0).unwrap().unwrap();
        let (b, second) = run.activate(1).unwrap().unwrap();
        assert_eq!(first, Deferred);
        assert_eq!(second, Immediate(Some(23)));

        // After seven items, b advances to d, but cannot lock in c yet.
        run.finish(1, b.id).unwrap();
        let (d, next) = run.activate(1).unwrap().unwrap();
        assert_eq!(next, Deferred);
        // After eight items, a can still claim c, keeping a 16/14 split.
        assert_eq!(run.checkpoint(0).unwrap(), Some(16));
        run.finish(0, a.id).unwrap();
        let (c, next) = run.activate(0).unwrap().unwrap();
        assert_eq!(next, Immediate(None));
        assert_eq!(run.checkpoint(1).unwrap(), None);
        run.finish(1, d.id).unwrap();
        run.finish(0, c.id).unwrap();
        assert!(run.scheduler.is_complete());
        assert_eq!(run.pending_lookaheads, 0);
    }

    #[test]
    fn no_checkpoint_when_small_or_out_of_work() {
        for sizes in [&[32][..], &[32, 32], &[4; 32]] {
            let items = manifest(sizes);
            let mut run = Execution::new(2, &items, None).unwrap();
            for worker in 0..sizes.len().min(2) {
                assert!(matches!(
                    run.activate(worker).unwrap(),
                    Some((_, Immediate(_)))
                ));
            }
        }
    }

    #[test]
    fn pairs_largest_reservations_with_smallest_active_units() {
        assert_eq!(initial_claims(2, &[9, 6, 5]), ["bc", "a"]);
        assert_eq!(initial_claims(2, &[9, 6, 5, 1]), ["bc", "ad"]);
        // Keep b before c when their equal sizes move ahead of a.
        assert_eq!(initial_claims(3, &[9, 6, 6, 5, 4]), ["bd", "ce", "a"]);
    }

    #[test]
    fn keeps_assignment_order_when_the_peak_ties_or_work_can_be_stolen() {
        assert_eq!(initial_claims(2, &[3, 3, 3, 3]), ["ac", "bd"]);
        assert_eq!(initial_claims(2, &[9, 6, 5, 5]), ["ac", "bd"]);
        assert_eq!(initial_claims(3, &[9, 9, 7, 6, 6]), ["ad", "be", "c"]);
        // The worker finishing b first can still claim the fifth unit.
        assert_eq!(initial_claims(2, &[10, 9, 8, 4, 4]), ["ac", "bd"]);
    }

    // Model the two immediate claims per worker, without dispatch overhead.
    // Costs are in milliseconds. Estimates can differ from the next run.
    fn model(workers: usize, costs: &[u64], estimates: &[u64]) -> (Vec<String>, u64) {
        let items = manifest(&vec![2; costs.len()]);
        let mut files = units(&items);
        if !estimates.is_empty() {
            let nanos = estimates
                .iter()
                .map(|ms| ms * 1_000_000)
                .collect::<Vec<_>>();
            pair_by_duration(workers, &mut files, &nanos);
        }
        let mut assignments = vec![String::new(); workers];
        let mut loads = vec![0; workers];
        for (slot, unit) in files.iter().enumerate() {
            let owner = slot % workers;
            assignments[owner].push_str(items[unit[0]].1.as_ref().unwrap());
            loads[owner] += costs[unit[0] / 2];
        }
        (assignments, loads.into_iter().max().unwrap())
    }

    #[test]
    fn equal_counts_can_hide_a_costly_immediate_reservation() {
        let costs = [480, 120, 300, 20];
        assert_eq!(initial_claims(2, &[2; 4]), ["ac", "bd"]);
        assert_eq!(model(2, &costs, &[]), (vec!["ac".into(), "bd".into()], 780));
        assert_eq!(
            model(2, &costs, &costs),
            (vec!["cb".into(), "ad".into()], 500)
        );
        let five = [700, 600, 300, 400, 100];
        assert_eq!(
            model(3, &five, &five),
            (vec!["dc".into(), "be".into(), "a".into()], 700)
        );
    }

    #[test]
    fn neutral_and_weak_gains_keep_cold_order_but_drift_can_hurt() {
        for costs in [
            [100; 4],            // equal
            [480, 300, 20, 120], // already balanced
            [48, 12, 30, 2],     // below 50 ms
            [2000, 40, 100, 5],  // below 10%
        ] {
            assert_eq!(model(2, &costs, &costs), model(2, &costs, &[]));
        }
        let old = [700, 500, 400];
        assert_eq!(model(2, &old, &[]).1, 1100);
        assert_eq!(model(2, &old, &old).1, 900);
        let changed = [300, 800, 500];
        assert_eq!(model(2, &changed, &[]).1, 800);
        assert_eq!(
            model(2, &changed, &old),
            (vec!["bc".into(), "a".into()], 1300)
        );
    }
}
