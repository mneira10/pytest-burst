mod batch;
mod placement;

use std::collections::{HashMap, HashSet, VecDeque};
use std::env;
use std::io::Write;
use std::sync::atomic::Ordering;
use std::sync::mpsc::{self, Receiver, TryRecvError};
use std::thread;
use std::time::{Duration, Instant};

use burst_discovery::{discover, Candidate, Config, DiscoveryError};
use burst_runtime::{worker_id, ControllerRequest, ControllerResponse, WorkerEvent, WorkerPool};
use burst_scheduler::Scheduler;
use serde_json::json;

use crate::{history::History, outcome, send, Result, INTERRUPTED};

const READ_AHEAD: usize = 64;
const CANCEL_GRACE: Duration = Duration::from_secs(3);
const SHUTDOWN_TIMEOUT: Duration = Duration::from_secs(60);

fn config(request: &ControllerRequest) -> Result<Config> {
    let mut config = Config::new(env::current_dir()?);
    config.paths.clone_from(&request.paths);
    if let Some(patterns) = &request.python_files {
        config.python_files.clone_from(patterns);
    }
    if let Some(exclusions) = &request.norecursedirs {
        config.norecursedirs.clone_from(exclusions);
    }
    if let Some(ignore) = &request.ignore {
        config.ignore.clone_from(ignore);
    }
    if let Some(globs) = &request.ignore_glob {
        config.ignore_glob.clone_from(globs);
    }
    Ok(config)
}

fn fallback(out: &mut impl Write, reason: impl ToString) -> Result<i32> {
    send(
        out,
        json!({"type": "fallback", "message": reason.to_string()}),
    )?;
    Ok(0)
}

pub fn run(request: ControllerRequest, out: &mut impl Write) -> Result<i32> {
    if request.workers == 0 || request.maxfail > 0 {
        return fallback(out, "these options require full pytest collection");
    }
    match request.dist.as_str() {
        "loadfile" | "loadscope" | "loadgroup" => return placement::run(request, out),
        "worksteal" => {}
        _ => return fallback(out, "unsupported distribution mode"),
    }
    let history = crate::history::prefetch();
    let mut files = match discover(config(&request)?) {
        Ok(files) => files,
        Err(reason) => return fallback(out, reason),
    };
    if files.has_grouped_selectors() {
        // Let pytest resolve the original, possibly interleaved arguments in
        // one collection. A missing node must stop even unrelated files from
        // running. Placement still steals whole files after workers agree.
        return placement::run(
            ControllerRequest {
                dist: "loadfile".into(),
                ..request
            },
            out,
        );
    }
    let first = match files.next() {
        None => return Ok(outcome::NO_TESTS),
        Some(Err(reason)) => return fallback(out, reason),
        Some(Ok(first)) => first,
    };

    let stream = stream_files(files)?;
    let mut pool = WorkerPool::spawn(&request)?;
    let mut run = Run::new(request.workers, history.ready())?;
    run.admit(first)?;
    let result = run.drive(
        &mut pool,
        stream,
        out,
        batch::Mode::configured(request.workers),
    );
    if INTERRUPTED.load(Ordering::Relaxed) {
        run.scheduler.cancel();
        if let Err(error) = pool.cancel(CANCEL_GRACE) {
            eprintln!("burst: interrupted during shutdown: {error}");
        }
        return Ok(outcome::INTERRUPTED);
    }
    match result {
        Ok(stop) => {
            pool.shutdown(SHUTDOWN_TIMEOUT)?;
            match stop {
                Stop::Complete => {
                    if let Some(history) = run.history {
                        history.save();
                    }
                    Ok(run.status)
                }
                Stop::Fallback(reason) => fallback(out, reason),
            }
        }
        Err(error) => {
            run.scheduler.cancel();
            // cancel preserves the first runtime error, which we're already
            // forwarding to pytest. Only log a separate cleanup failure.
            if let Err(cleanup) = pool.cancel(CANCEL_GRACE) {
                if !error.is::<burst_runtime::RuntimeError>() {
                    eprintln!("burst: worker cleanup failed: {cleanup}");
                }
            }
            Err(error)
        }
    }
}

// Traversing an unrelated directory must not hold up a worker that is ready
// for a file we already have. A bounded channel limits read-ahead. An explicit
// end marker distinguishes a finished traversal from a lost producer.
type FileStream = Receiver<std::result::Result<Option<Candidate>, DiscoveryError>>;

fn stream_files(files: burst_discovery::Discovery<'static>) -> Result<FileStream> {
    let (tx, rx) = mpsc::sync_channel(READ_AHEAD);
    thread::Builder::new()
        .name("discovery".into())
        .spawn(move || {
            for candidate in files {
                if tx.send(candidate.map(Some)).is_err() {
                    return;
                }
            }
            let _ = tx.send(Ok(None));
        })?;
    Ok(rx)
}

enum Stop {
    Complete,
    Fallback(DiscoveryError),
}

struct Active {
    owner: usize,
    file: Candidate,
    started: Instant,
    progress: Progress,
}

enum Progress {
    Whole,
    Adaptive,
    Sampling(batch::Sample),
    Split { counted: bool, both_running: bool },
}

struct Run {
    scheduler: Scheduler,
    history: Option<History>,
    queued: HashMap<u64, Candidate>,
    next_id: u64,
    idle: VecDeque<usize>,
    running: HashMap<u64, Active>,
    // A recipient gets a unique pool task, but shares the file assignment.
    peers: HashMap<u64, u64>,
    unavailable: HashSet<usize>,
    dispatched: bool,
    status: i32,
    trace: bool,
}

impl Run {
    fn new(workers: usize, history: Option<History>) -> Result<Self> {
        Ok(Self {
            scheduler: Scheduler::new(workers)?,
            history,
            queued: HashMap::new(),
            next_id: 0,
            idle: VecDeque::new(),
            running: HashMap::new(),
            peers: HashMap::new(),
            unavailable: HashSet::new(),
            dispatched: false,
            status: outcome::NO_TESTS,
            trace: env::var_os("PYTEST_BURST_TRACE").is_some_and(|value| value == "1"),
        })
    }

    fn admit(&mut self, candidate: Candidate) -> Result<()> {
        let id = self.next_id;
        self.next_id += 1;
        let estimate = self
            .history
            .as_mut()
            .and_then(|history| history.estimate(id, &candidate));
        self.scheduler.enqueue(id, estimate, None)?;
        self.queued.insert(id, candidate);
        Ok(())
    }

    fn dispatch(
        &mut self,
        pool: &mut WorkerPool,
        mode: batch::Mode,
        out: &mut impl Write,
    ) -> Result<()> {
        while !self.queued.is_empty() && !INTERRUPTED.load(Ordering::Relaxed) {
            let Some(worker) = self.idle.pop_front() else {
                break;
            };
            let assignment = self
                .scheduler
                .next(worker)?
                .ok_or("scheduler lost queued work")?;
            let id = assignment.id;
            let file = self
                .queued
                .remove(&id)
                .ok_or("scheduler returned unknown task")?;
            file.validate()?;
            let [path] = file.args.as_slice() else {
                return Err("expected one selector per task".into());
            };
            if self.trace {
                if let Some(donor) = assignment.stolen_from {
                    eprintln!(
                        "burst: {} stole task {id} from {}: {path}",
                        worker_id(worker),
                        worker_id(donor)
                    );
                } else {
                    eprintln!("burst: {} took task {id}: {path}", worker_id(worker));
                }
            }
            let path = path.clone();
            self.running.insert(
                id,
                Active {
                    owner: worker,
                    file,
                    started: Instant::now(),
                    progress: if mode == batch::Mode::Adaptive {
                        Progress::Adaptive
                    } else {
                        Progress::Whole
                    },
                },
            );
            // Even a partial write can start tests. Never request fallback
            // after the first dispatch, including when earlier files were empty.
            self.dispatched = true;
            match mode {
                batch::Mode::Whole => pool.dispatch(worker, id, path)?,
                batch::Mode::Adaptive => pool.dispatch_adaptive(worker, id, path)?,
                batch::Mode::Eager => return self.dispatch_batch(pool, worker, id, path, out),
            }
        }
        Ok(())
    }

    fn handle(&mut self, worker: usize, event: WorkerEvent, out: &mut impl Write) -> Result<()> {
        match &event {
            WorkerEvent::Ready => {
                self.idle.push_back(worker);
                return Ok(());
            }
            WorkerEvent::Collected { task_id, nodeids } => {
                if let Some(id) = self.peers.get(task_id) {
                    // An adaptive donor has already announced the entire file.
                    // The pool still verifies the recipient's exact selection.
                    if matches!(
                        self.running[id].progress,
                        Progress::Split { counted: true, .. }
                    ) {
                        return Ok(());
                    }
                } else if nodeids.len() >= 8 {
                    let active = self.running.get_mut(task_id).ok_or("unknown collection")?;
                    if matches!(active.progress, Progress::Adaptive) {
                        active.progress = Progress::Sampling(batch::Sample::new(
                            active.started.elapsed(),
                            nodeids,
                        ));
                    }
                }
            }
            WorkerEvent::Report { task_id, data, .. } => {
                if let Some(Active {
                    progress: Progress::Sampling(sample),
                    ..
                }) = self.running.get_mut(task_id)
                {
                    sample.observe(data);
                }
            }
            WorkerEvent::Done {
                task_id,
                exitstatus,
                can_receive,
            } => {
                if *can_receive == Some(false) {
                    self.unavailable.insert(worker);
                }
                let id = self.peers.remove(task_id).unwrap_or(*task_id);
                let active = self
                    .running
                    .get_mut(&id)
                    .ok_or("unexpected task completion")?;
                if let Progress::Split {
                    both_running: both @ true,
                    ..
                } = &mut active.progress
                {
                    *both = false;
                } else {
                    let elapsed = active.started.elapsed();
                    self.scheduler.finish(active.owner, id, elapsed)?;
                    if !matches!(active.progress, Progress::Split { .. }) {
                        if let Some(history) = &mut self.history {
                            history.finish(id, *exitstatus, elapsed);
                        }
                    }
                    self.running.remove(&id);
                }
                self.idle.push_back(worker);
                self.status = outcome::combine(self.status, *exitstatus)?;
            }
            WorkerEvent::Error { message } => return Err(message.clone().into()),
            WorkerEvent::CollectReport { .. } => {}
            _ => return Err("unexpected control event".into()),
        }
        send(
            out,
            ControllerResponse::Worker {
                worker_id: worker_id(worker),
                event,
            },
        )
    }

    fn drive(
        &mut self,
        pool: &mut WorkerPool,
        stream: FileStream,
        out: &mut impl Write,
        mode: batch::Mode,
    ) -> Result<Stop> {
        let mut eof = false;
        loop {
            if INTERRUPTED.load(Ordering::Relaxed) {
                return Ok(Stop::Complete);
            }
            // A collection or usage error stops dispatch. Drain already
            // running files so their reports and fixture teardown survive.
            if matches!(self.status, 2..=4) {
                if self.running.is_empty() {
                    return Ok(Stop::Complete);
                }
            } else {
                while !eof && self.queued.len() < READ_AHEAD {
                    match stream.try_recv() {
                        Ok(Ok(Some(file))) => self.admit(file)?,
                        Ok(Ok(None)) => eof = true,
                        Ok(Err(error)) if !self.dispatched => return Ok(Stop::Fallback(error)),
                        Ok(Err(error)) => return Err(error.into()),
                        Err(TryRecvError::Empty) => break,
                        Err(TryRecvError::Disconnected) => return Err("discovery aborted".into()),
                    }
                }
                self.dispatch(pool, mode.for_dispatch(eof && self.next_id == 1), out)?;
                if eof && self.scheduler.is_complete() {
                    return Ok(Stop::Complete);
                }
            }

            // Wait for worker events without a barrier on startup or discovery.
            let timeout = if !eof && self.queued.is_empty() {
                Duration::from_millis(5)
            } else {
                Duration::from_millis(50)
            };
            if let Some((worker, event)) = pool.recv_timeout(timeout)? {
                if let WorkerEvent::Checkpoint { task_id, completed } = event {
                    if eof && self.queued.is_empty() && !matches!(self.status, 2..=4) {
                        self.checkpoint(pool, worker, task_id, completed, out)?;
                    } else {
                        pool.continue_batch(worker, task_id, completed)?;
                    }
                } else {
                    self.handle(worker, event, out)?;
                }
            }
        }
    }
}
