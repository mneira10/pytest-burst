//! The coordinator owns one scheduler per run. Files are eligible immediately.
//! Supply a previous duration at admission to use history from any source.
//!
//! ```
//! use burst_scheduler::{Assignment, Scheduler};
//! use std::time::Duration;
//!
//! let mut scheduler = Scheduler::new(2)?;
//! scheduler.enqueue(42, None, None)?;
//! assert_eq!(scheduler.next(0)?, Some(Assignment { id: 42, stolen_from: None }));
//! assert_eq!(scheduler.next(1)?, None); // More files may still arrive.
//! scheduler.enqueue(43, None, None)?;
//! let assignment = scheduler.next(1)?.unwrap();
//! scheduler.finish(1, assignment.id, Duration::from_millis(15))?;
//! scheduler.finish(0, 42, Duration::from_millis(120))?;
//! // The coordinator also checks that discovery has ended.
//! assert!(scheduler.is_complete());
//! # Ok::<(), burst_scheduler::Error>(())
//! ```

use std::collections::{BTreeMap, HashMap, VecDeque};
use std::fmt;
use std::time::Duration;

pub mod transfer;

/// The two key spaces are independent. Choose keys according to pytest's
/// placement constraints before admission.
#[derive(Clone, Debug, Eq, Hash, PartialEq)]
pub enum Affinity {
    /// Prefer the worker that most recently started matching work. May be stolen.
    Locality(String),
    /// Pin all matching tasks to the first placement for the entire run.
    Strict(String),
}

/// A claim is exclusive as soon as [`Scheduler::next`] returns it.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub struct Assignment {
    pub id: u64,
    /// The previous queue owner, if this was a steal.
    pub stolen_from: Option<usize>,
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum TaskState {
    Queued { worker: usize },
    Running { worker: usize },
    Finished { worker: usize, elapsed: Duration },
    Interrupted { worker: usize },
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum Error {
    NoWorkers,
    UnknownWorker(usize),
    WorkerCrashed(usize),
    WorkerBusy {
        worker: usize,
        id: u64,
    },
    Stopped,
    DuplicateTask(u64),
    UnknownTask(u64),
    InvalidCompletion {
        worker: usize,
        id: u64,
        state: TaskState,
    },
}

impl fmt::Display for Error {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::NoWorkers => write!(f, "scheduling requires at least one worker"),
            Self::UnknownWorker(worker) => write!(f, "unknown worker {worker}"),
            Self::WorkerCrashed(worker) => write!(f, "worker {worker} has crashed"),
            Self::WorkerBusy { worker, id } => write!(f, "worker {worker} is running task {id}"),
            Self::Stopped => write!(f, "scheduling has stopped"),
            Self::DuplicateTask(id) => write!(f, "task {id} was already admitted"),
            Self::UnknownTask(id) => write!(f, "unknown task {id}"),
            Self::InvalidCompletion { worker, id, state } => {
                write!(
                    f,
                    "worker {worker} cannot finish task {id} in state {state:?}"
                )
            }
        }
    }
}

impl std::error::Error for Error {}

#[derive(Debug)]
struct Task {
    id: u64,
    estimate: Option<Duration>,
    affinity: Option<Affinity>,
}

#[derive(Debug, Default)]
struct Worker {
    queue: VecDeque<Task>,
    running: Option<Task>,
    crashed: bool,
    // Charge running work until its completion. Keeping unknowns separate
    // lets a later estimate inform the load of files already in the queues.
    estimated_ns: u128,
    unknown: usize,
}

impl Worker {
    fn load(&self, fallback_ns: u128) -> u128 {
        self.estimated_ns + self.unknown as u128 * fallback_ns
    }

    fn charge(&mut self, task: &Task) {
        if let Some(d) = task.estimate {
            self.estimated_ns += d.as_nanos();
        } else {
            self.unknown += 1;
        }
    }

    fn uncharge(&mut self, task: &Task) {
        if let Some(d) = task.estimate {
            self.estimated_ns -= d.as_nanos();
        } else {
            self.unknown -= 1;
        }
    }

    fn enqueue(&mut self, task: Task) {
        self.charge(&task);
        if task.estimate.is_some() {
            // Stable for equal estimates. Unknown files follow in FIFO order.
            let index = self
                .queue
                .partition_point(|other| other.estimate >= task.estimate);
            self.queue.insert(index, task);
        } else {
            self.queue.push_back(task);
        }
    }

    fn steal_index(&self) -> Option<usize> {
        // On a cold queue take the tail, leaving the owner's next file alone.
        if self.queue.front()?.estimate.is_none() && self.queue.back()?.affinity.is_none() {
            return Some(self.queue.len() - 1);
        }
        // Prefer an expensive ungrouped file over breaking fixture locality.
        self.queue
            .iter()
            .position(|task| task.affinity.is_none())
            .or_else(|| {
                self.queue
                    .iter()
                    .position(|task| matches!(task.affinity, Some(Affinity::Locality(_))))
            })
    }
}

/// All transitions, including removal from a donor and claiming on a thief,
/// happen in one exclusive borrow. Concurrent callers can share a mutex.
#[derive(Debug)]
pub struct Scheduler {
    workers: Vec<Worker>,
    tasks: BTreeMap<u64, TaskState>,
    placements: HashMap<Affinity, usize>,
    cursor: usize,
    history_ns: u128,
    history_count: u128,
    finished: usize,
    stopped: bool,
}

impl Scheduler {
    pub fn new(workers: usize) -> Result<Self, Error> {
        if workers == 0 {
            return Err(Error::NoWorkers);
        }
        Ok(Self {
            workers: (0..workers).map(|_| Worker::default()).collect(),
            tasks: BTreeMap::new(),
            placements: HashMap::new(),
            cursor: 0,
            history_ns: 0,
            history_count: 0,
            finished: 0,
            stopped: false,
        })
    }

    /// Admit a unique file and return its initial queue index. Without an
    /// existing affinity, known files go to the least loaded worker and
    /// unknown files spread round-robin. Ties on load favor lower indices.
    pub fn enqueue(
        &mut self,
        id: u64,
        estimate: Option<Duration>,
        affinity: Option<Affinity>,
    ) -> Result<usize, Error> {
        if self.stopped {
            return Err(Error::Stopped);
        }
        if self.tasks.contains_key(&id) {
            return Err(Error::DuplicateTask(id));
        }
        // A recorded zero can come from timer resolution. Give it some
        // weight so a stream of such files still spreads across workers.
        let estimate = estimate.map(|d| d.max(Duration::from_nanos(1)));
        if let Some(d) = estimate {
            self.history_ns += d.as_nanos();
            self.history_count += 1;
        }
        let existing = affinity.as_ref().and_then(|key| self.placements.get(key));
        let worker = if let Some(&worker) = existing {
            worker
        } else if estimate.is_some() {
            let fallback = self.fallback_ns();
            (0..self.workers.len())
                .min_by_key(|&i| self.workers[i].load(fallback))
                .unwrap()
        } else {
            let worker = self.cursor;
            self.cursor = (self.cursor + 1) % self.workers.len();
            worker
        };
        if let (None, Some(key)) = (existing, &affinity) {
            self.placements.insert(key.clone(), worker);
        }
        self.workers[worker].enqueue(Task {
            id,
            estimate,
            affinity,
        });
        self.tasks.insert(id, TaskState::Queued { worker });
        Ok(worker)
    }

    // With no history this makes load a file count. Otherwise unknown
    // durations use the mean of supplied estimates, including completed files.
    fn fallback_ns(&self) -> u128 {
        (self.history_ns / self.history_count.max(1)).max(1)
    }

    fn check_worker(&self, worker: usize) -> Result<(), Error> {
        match self.workers.get(worker) {
            None => Err(Error::UnknownWorker(worker)),
            Some(w) if w.crashed => Err(Error::WorkerCrashed(worker)),
            Some(_) => Ok(()),
        }
    }

    /// Claim one file for an idle worker. Take local work first, then steal
    /// from the heaviest eligible queue. Load includes the full estimate for
    /// in-flight work until completion. An empty result means no eligible
    /// work right now. Call again when more files arrive.
    pub fn next(&mut self, worker: usize) -> Result<Option<Assignment>, Error> {
        self.check_worker(worker)?;
        if self.stopped {
            return Ok(None);
        }
        if let Some(task) = &self.workers[worker].running {
            return Err(Error::WorkerBusy {
                worker,
                id: task.id,
            });
        }
        let (task, stolen_from) = if let Some(task) = self.workers[worker].queue.pop_front() {
            (task, None)
        } else if let Some((donor, index)) = self.steal_target() {
            let source = &mut self.workers[donor];
            let task = source.queue.remove(index).unwrap();
            source.uncharge(&task);
            self.workers[worker].charge(&task);
            (task, Some(donor))
        } else {
            return Ok(None);
        };
        if let Some(key @ Affinity::Locality(_)) = &task.affinity {
            *self.placements.get_mut(key).unwrap() = worker;
        }
        let id = task.id;
        self.workers[worker].running = Some(task);
        self.tasks.insert(id, TaskState::Running { worker });
        Ok(Some(Assignment { id, stolen_from }))
    }

    fn steal_target(&self) -> Option<(usize, usize)> {
        let fallback = self.fallback_ns();
        // max_by_key keeps the last tie, so visit the lowest index last.
        self.workers
            .iter()
            .enumerate()
            .rev()
            .filter_map(|(donor, worker)| Some((donor, worker.steal_index()?)))
            .max_by_key(|&(donor, _)| self.workers[donor].load(fallback))
    }

    /// Record one completion from the current owner, including after a stop.
    /// A rejected report never changes the assignment or recorded duration.
    pub fn finish(&mut self, worker: usize, id: u64, elapsed: Duration) -> Result<(), Error> {
        self.check_worker(worker)?;
        let state = self.tasks.get_mut(&id).ok_or(Error::UnknownTask(id))?;
        if *state != (TaskState::Running { worker }) {
            return Err(Error::InvalidCompletion {
                worker,
                id,
                state: *state,
            });
        }
        let owner = &mut self.workers[worker];
        let task = owner.running.take().unwrap();
        owner.uncharge(&task);
        *state = TaskState::Finished { worker, elapsed };
        self.finished += 1;
        Ok(())
    }

    /// Stop admission and dispatch permanently. Live workers can still report
    /// files already in flight while the coordinator handles teardown.
    pub fn cancel(&mut self) {
        self.stopped = true;
    }

    /// Stop the run and return the interrupted file, if any. Its ownership
    /// is uncertain, so it must never be retried in this run.
    pub fn worker_crashed(&mut self, worker: usize) -> Result<Option<u64>, Error> {
        self.check_worker(worker)?;
        self.cancel();
        let owner = &mut self.workers[worker];
        owner.crashed = true;
        let Some(task) = owner.running.take() else {
            return Ok(None);
        };
        owner.uncharge(&task);
        self.tasks
            .insert(task.id, TaskState::Interrupted { worker });
        Ok(Some(task.id))
    }

    pub fn state(&self, id: u64) -> Option<TaskState> {
        self.tasks.get(&id).copied()
    }

    /// Queued, running and interrupted file IDs in ascending order.
    pub fn unfinished(&self) -> Vec<u64> {
        self.tasks
            .iter()
            .filter_map(|(&id, state)| (!matches!(state, TaskState::Finished { .. })).then_some(id))
            .collect()
    }

    /// All files admitted so far have finished and the run was never stopped.
    /// Discovery EOF is a separate condition owned by the caller.
    pub fn is_complete(&self) -> bool {
        !self.stopped && self.finished == self.tasks.len()
    }
}
