use std::collections::{HashMap, VecDeque};
use std::env;
use std::io::Write;
use std::sync::atomic::Ordering;
use std::sync::mpsc::{self, Receiver, TryRecvError};
use std::thread;
use std::time::{Duration, Instant};

use burst_discovery::{discover, Candidate, Config};
use burst_runtime::{worker_id, ControllerRequest, ControllerResponse, WorkerEvent, WorkerPool};
use burst_scheduler::Scheduler;
use serde_json::json;

use crate::{outcome, send, Result, INTERRUPTED};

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
    if request.workers == 0 || request.dist != "worksteal" || request.maxfail > 0 {
        return fallback(out, "these options require full pytest collection");
    }
    let mut files = match discover(config(&request)?) {
        Ok(files) => files,
        Err(reason) => return fallback(out, reason),
    };
    if files.has_grouped_selectors() {
        return fallback(out, "multiple selectors on the same file");
    }
    let first = match files.next() {
        None => return Ok(outcome::NO_TESTS),
        Some(Err(reason)) => return fallback(out, reason),
        Some(Ok(first)) => first,
    };

    // From this point even a partial write to a worker may have started tests.
    // Never restart pytest or give the same task to a second worker.
    let mut run = Run::new(request.workers)?;
    run.admit(first)?;
    let stream = stream_files(files)?;
    let mut pool = WorkerPool::spawn(&request)?;
    let result = run.drive(&mut pool, stream, out);
    if INTERRUPTED.load(Ordering::Relaxed) {
        run.scheduler.cancel();
        if let Err(error) = pool.cancel(CANCEL_GRACE) {
            eprintln!("burst: interrupted during shutdown: {error}");
        }
        return Ok(outcome::INTERRUPTED);
    }
    match result {
        Ok(status) => {
            pool.shutdown(SHUTDOWN_TIMEOUT)?;
            Ok(status)
        }
        Err(error) => {
            run.scheduler.cancel();
            if let Err(cleanup) = pool.cancel(CANCEL_GRACE) {
                eprintln!("burst: worker cleanup failed: {cleanup}");
            }
            Err(error)
        }
    }
}

// Traversing an unrelated directory must not hold up a worker that is ready
// for a file we already have. A bounded channel limits read-ahead. An explicit
// end marker distinguishes a finished traversal from a lost producer.
type FileStream = Receiver<ResultFile>;
type ResultFile = std::result::Result<Option<Candidate>, String>;

fn stream_files(files: burst_discovery::Discovery<'static>) -> Result<FileStream> {
    let (tx, rx) = mpsc::sync_channel(64);
    thread::Builder::new()
        .name("discovery".into())
        .spawn(move || {
            for candidate in files {
                let item = candidate.map(Some).map_err(|err| err.to_string());
                if tx.send(item).is_err() {
                    return;
                }
            }
            let _ = tx.send(Ok(None));
        })?;
    Ok(rx)
}

struct Run {
    scheduler: Scheduler,
    queued: HashMap<u64, Candidate>,
    next_id: u64,
    idle: VecDeque<usize>,
    running: HashMap<u64, Instant>,
    status: i32,
    trace: bool,
}

impl Run {
    fn new(workers: usize) -> Result<Self> {
        Ok(Self {
            scheduler: Scheduler::new(workers)?,
            queued: HashMap::new(),
            next_id: 0,
            idle: VecDeque::new(),
            running: HashMap::new(),
            status: outcome::NO_TESTS,
            trace: env::var_os("PYTEST_BURST_TRACE").is_some_and(|value| value == "1"),
        })
    }

    fn admit(&mut self, candidate: Candidate) -> Result<()> {
        let id = self.next_id;
        self.next_id += 1;
        self.scheduler.enqueue(id, None, None)?;
        self.queued.insert(id, candidate);
        Ok(())
    }

    fn dispatch(&mut self, pool: &mut WorkerPool) -> Result<()> {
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
            self.running.insert(id, Instant::now());
            pool.dispatch(worker, id, path.clone())?;
        }
        Ok(())
    }

    fn handle(&mut self, worker: usize, event: WorkerEvent, out: &mut impl Write) -> Result<()> {
        match &event {
            WorkerEvent::Ready => {
                self.idle.push_back(worker);
                return Ok(());
            }
            WorkerEvent::Done {
                task_id,
                exitstatus,
            } => {
                let started = self
                    .running
                    .remove(task_id)
                    .ok_or("unexpected task completion")?;
                self.scheduler.finish(worker, *task_id, started.elapsed())?;
                self.idle.push_back(worker);
                self.status = outcome::combine(self.status, *exitstatus)?;
            }
            WorkerEvent::Error { message } => return Err(message.clone().into()),
            _ => {}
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
    ) -> Result<i32> {
        let mut eof = false;
        loop {
            if INTERRUPTED.load(Ordering::Relaxed) {
                return Ok(outcome::INTERRUPTED);
            }
            // A collection or usage error stops dispatch. Drain already
            // running files so their reports and fixture teardown survive.
            if matches!(self.status, 2..=4) {
                if self.running.is_empty() {
                    return Ok(self.status);
                }
            } else {
                while !eof && self.queued.len() < 64 {
                    match stream.try_recv() {
                        Ok(Ok(Some(file))) => self.admit(file)?,
                        Ok(Ok(None)) => eof = true,
                        Ok(Err(error)) => return Err(error.into()),
                        Err(TryRecvError::Empty) => break,
                        Err(TryRecvError::Disconnected) => return Err("discovery aborted".into()),
                    }
                }
                self.dispatch(pool)?;
                if eof && self.scheduler.is_complete() {
                    return Ok(self.status);
                }
            }

            // Wait for worker events without a barrier on startup or discovery.
            let timeout = if !eof && self.queued.is_empty() {
                Duration::from_millis(5)
            } else {
                Duration::from_millis(50)
            };
            if let Some((worker, event)) = pool.recv_timeout(timeout)? {
                self.handle(worker, event, out)?;
            }
        }
    }
}
