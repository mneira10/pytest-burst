//! Opt-in, one-file worksteal. Negotiate at the collection boundary, before
//! pytest has started setup for any item. Never block discovery or other files.
use std::collections::HashSet;
use std::io::Write;
use std::sync::atomic::Ordering;
use std::time::{Duration, Instant};

use burst_discovery::Candidate;
use burst_runtime::{worker_id, ControllerRequest, ControllerResponse, WorkerEvent, WorkerPool};
use burst_scheduler::transfer::BatchTransfer;

use super::Run;
use crate::{outcome, send, Result, INTERRUPTED};

// Item count alone cannot tell us whether a second import will pay for itself.
// Require the caller to opt in for independent, expensive items as well.
const MIN_ITEMS: usize = 64;
const ACK_TIMEOUT: Duration = Duration::from_secs(60);

pub(super) fn enabled(request: &ControllerRequest) -> bool {
    request.dist == "worksteal"
        && request.workers >= 2
        && std::env::var_os("PYTEST_BURST_SPLIT").is_some_and(|v| v == "1")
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
    // No other files are active. Late startup notifications may interleave
    // with any step of the handshake.
    fn batch_reply(&mut self, pool: &mut WorkerPool, expected: usize) -> Result<WorkerEvent> {
        let deadline = Instant::now() + ACK_TIMEOUT;
        loop {
            match next(pool, Some(deadline))? {
                (worker, WorkerEvent::Ready) => self.idle.push_back(worker),
                (worker, event) if worker == expected => return Ok(event),
                _ => return Err("unexpected worker during batch handoff".into()),
            }
        }
    }

    pub(super) fn dispatch_batch(
        &mut self,
        pool: &mut WorkerPool,
        donor: usize,
        id: u64,
        file: &Candidate,
        out: &mut impl Write,
    ) -> Result<()> {
        let path = &file.args[0];
        pool.prepare_batch(donor, id, path.clone(), None)?;
        let WorkerEvent::Prepared {
            nodeids,
            splittable,
            ..
        } = self.batch_reply(pool, donor)?
        else {
            return Err("missing donor selection".into());
        };
        file.validate()?;
        if !splittable || nodeids.len() < MIN_ITEMS {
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
        // A fresh pool task ID also identifies this one transfer. The
        // scheduler keeps a single file assignment until both halves finish.
        let peer_id = self.next_id;
        self.next_id += 1;
        let cut = nodeids.len().div_ceil(2);
        let mut transfer = BatchTransfer::new(peer_id, donor, recipient, nodeids[cut..].to_vec())?;
        transfer.release(donor)?;
        pool.release_batch(donor, id, peer_id, recipient, nodeids[cut..].to_vec())?;
        let WorkerEvent::Released {
            transfer_id,
            recipient: target,
            nodeids: removed,
            ..
        } = self.batch_reply(pool, donor)?
        else {
            return Err("missing batch release".into());
        };
        transfer.acknowledge_removal(transfer_id, donor, target, &removed)?;

        file.validate()?;
        pool.prepare_batch(recipient, peer_id, path.clone(), Some(cut))?;
        let WorkerEvent::Prepared {
            nodeids: other,
            splittable: true,
            ..
        } = self.batch_reply(pool, recipient)?
        else {
            return Err("recipient cannot split this collection".into());
        };
        if other != nodeids {
            return Err("recipient collection differs from donor".into());
        }
        file.validate()?;
        if INTERRUPTED.load(Ordering::Relaxed) {
            return Err("interrupted before batch start".into());
        }
        transfer.start(recipient, &other[cut..])?;
        // This is the only file. The donor's status covers only its own
        // items and a two-worker duration cannot estimate a whole-file run.
        self.history = None;
        if self.trace {
            eprintln!(
                "burst: {} released {} items to {} (transfer {peer_id}): {path}",
                worker_id(donor),
                removed.len(),
                worker_id(recipient)
            );
        }
        pool.start_batch(donor, id, nodeids[..cut].to_vec())?;
        pool.start_batch(recipient, peer_id, removed)?;
        self.drain_peer(pool, donor, recipient, out)
    }

    // Forward the two disjoint Collected selections and all reports as usual.
    // Defer the scheduler's file completion if the donor finishes first.
    fn drain_peer(
        &mut self,
        pool: &mut WorkerPool,
        donor: usize,
        recipient: usize,
        out: &mut impl Write,
    ) -> Result<()> {
        let mut donor_done = None;
        loop {
            let (worker, event) = next(pool, None)?;
            if let WorkerEvent::Done { exitstatus, .. } = event {
                if worker == donor {
                    donor_done = Some(event);
                    continue;
                }
                if worker != recipient {
                    return Err("unexpected batch completion".into());
                }
                self.status = outcome::combine(self.status, exitstatus)?;
                self.idle.push_back(recipient);
                send(
                    out,
                    ControllerResponse::Worker {
                        worker_id: worker_id(worker),
                        event,
                    },
                )?;
                if let Some(done) = donor_done {
                    self.handle(donor, done, out)?;
                }
                return Ok(());
            }
            self.handle(worker, event, out)?;
        }
    }
}
