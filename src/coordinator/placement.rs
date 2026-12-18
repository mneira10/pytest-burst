//! Explicit placement modes collect once on every worker. The coordinator
//! owns all unstarted units and never sends a partial unit to a worker.

use std::collections::{HashMap, HashSet};
use std::io::Write;
use std::sync::atomic::Ordering;
use std::time::{Duration, Instant};

use burst_runtime::{worker_id, ControllerRequest, ControllerResponse, WorkerEvent, WorkerPool};
use burst_scheduler::{Assignment, Scheduler};

use super::{CANCEL_GRACE, SHUTDOWN_TIMEOUT};
use crate::{outcome, send, Result, INTERRUPTED};

type Manifest = Vec<(String, Option<String>)>;
const POLL: Duration = Duration::from_millis(50);

pub(super) fn run(request: ControllerRequest, out: &mut impl Write) -> Result<i32> {
    let mut pool = WorkerPool::spawn(&request)?;
    let result = drive(&request, &mut pool, out);
    if INTERRUPTED.load(Ordering::Relaxed) || result.is_err() {
        // Never requeue work or request fallback, even on a partial write.
        let _ = pool.cancel(CANCEL_GRACE);
        if INTERRUPTED.load(Ordering::Relaxed) {
            return Ok(outcome::INTERRUPTED);
        }
    } else {
        pool.shutdown(SHUTDOWN_TIMEOUT)?;
    }
    result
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

fn drive(request: &ControllerRequest, pool: &mut WorkerPool, out: &mut impl Write) -> Result<i32> {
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
            return Ok(outcome::INTERRUPTED);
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
        return Ok(status);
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
        return Ok(outcome::NO_TESTS);
    }

    Execution::new(request.workers, &items)?.execute(pool, out)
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
    lanes: Vec<Lane>,
    trace: bool,
}

impl<'a> Execution<'a> {
    fn new(workers: usize, items: &'a Manifest) -> Result<Self> {
        // A single worker satisfies every placement key. Grouping or sorting
        // would undo collection hooks that interleave files or classes.
        let mut units = if workers == 1 {
            vec![(0..items.len()).collect()]
        } else {
            units(items)
        };
        let mut scheduler = Scheduler::new(2 * workers)?;
        // Round-robin admission pairs slot i with i + workers. When every
        // unit fits in these slots, no later steal can rebalance the pairs.
        // Pair the largest reservations with the smallest active units only
        // if this strictly lowers the maximum item count on any worker.
        if workers < units.len() && units.len() <= 2 * workers {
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
            units,
            scheduler,
            lanes,
            trace: std::env::var_os("PYTEST_BURST_TRACE").is_some_and(|value| value == "1"),
        })
    }

    fn dispatch(&mut self, worker: usize, pool: &mut WorkerPool) -> Result<()> {
        let workers = self.lanes.len();
        let lane = &mut self.lanes[worker];
        let Some(Assignment { id, stolen_from }) = lane.reserved.take() else {
            return Ok(());
        };
        lane.reserved = self.scheduler.next(lane.other_slot(workers))?;
        let next_index = lane.reserved.map(|next| self.units[next.id as usize][0]);
        let indices = &self.units[id as usize];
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
        lane.started = Instant::now();
        pool.run_placement(worker, id, indices.clone(), next_index)?;
        Ok(())
    }

    fn execute(mut self, pool: &mut WorkerPool, out: &mut impl Write) -> Result<i32> {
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
                WorkerEvent::Done {
                    task_id,
                    exitstatus,
                    ..
                } => {
                    let lane = &mut self.lanes[worker];
                    self.scheduler
                        .finish(lane.slot, *task_id, lane.started.elapsed())?;
                    lane.slot = lane.other_slot(workers);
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
    use super::{units, Execution, Manifest};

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

    // Label the units a, b, ... and claim the same two slots as dispatch.
    fn initial_claims(workers: usize, sizes: &[usize]) -> Vec<String> {
        let mut items = Manifest::new();
        for (name, &size) in ('a'..).zip(sizes) {
            items.extend((0..size).map(|i| (format!("{name}::{i}"), Some(name.to_string()))));
        }
        let mut run = Execution::new(workers, &items).unwrap();
        run.lanes
            .iter()
            .map(|lane| {
                let next = run.scheduler.next(lane.other_slot(workers)).unwrap();
                [lane.reserved, next]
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
}
