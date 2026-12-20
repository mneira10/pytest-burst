//! Local pytest workers. See the crate README for the wire protocol and lifecycle.
mod process;
mod reconcile;
mod wire;

use std::collections::HashSet;
use std::fmt;
use std::path::Path;
use std::sync::mpsc::{self, Receiver, RecvTimeoutError};
use std::time::{Duration, Instant};

use process::{Message, Process};
use reconcile::Task;
pub use wire::*;

/// xdist-compatible identity for a pool index.
pub fn worker_id(index: usize) -> String {
    format!("gw{index}")
}

#[derive(Debug, Clone)]
pub struct RuntimeError {
    pub worker: Option<usize>,
    pub task_id: Option<u64>,
    pub message: String,
}

impl RuntimeError {
    fn new(worker: Option<usize>, task_id: Option<u64>, message: impl Into<String>) -> Self {
        Self {
            worker,
            task_id,
            message: message.into(),
        }
    }
}

impl fmt::Display for RuntimeError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        if let Some(worker) = self.worker {
            write!(f, "{}: ", worker_id(worker))?;
        }
        if let Some(task) = self.task_id {
            write!(f, "task {task}: ")?;
        }
        f.write_str(&self.message)
    }
}

impl std::error::Error for RuntimeError {}

enum State {
    Starting,
    Idle,
    Running(Task),
}

struct Worker {
    process: Process,
    state: State,
    deadline: Option<Instant>,
    shutdown_written: bool,
    eof: bool,
}

impl Worker {
    fn task_id(&self) -> Option<u64> {
        match &self.state {
            State::Running(task) => Some(task.id),
            _ => None,
        }
    }

    fn error(&self, index: usize, message: impl Into<String>) -> RuntimeError {
        RuntimeError::new(Some(index), self.task_id(), message)
    }

    fn accept(&mut self, event: &WorkerEvent) -> Result<(), String> {
        match (&mut self.state, event) {
            (_, WorkerEvent::Error { message }) => return Err(format!("worker error: {message}")),
            (State::Starting, WorkerEvent::Ready) => {}
            (_, WorkerEvent::Ready) => return Err("duplicate ready acknowledgement".into()),
            (State::Starting, _) => return Err("missing ready acknowledgement".into()),
            (State::Idle, _) => {
                return Err(format!(
                    "unexpected event for idle worker, task {:?}",
                    event.task_id()
                ))
            }
            (State::Running(task), _) => {
                task.accept(event)?;
                if !matches!(event, WorkerEvent::Done { .. }) {
                    return Ok(());
                }
            }
        }
        self.state = State::Idle;
        self.deadline = None;
        Ok(())
    }
}

/// An event-driven pool. The caller schedules only on Ready and Done. An error
/// from the transport or protocol makes the pool unusable for further work.
pub struct WorkerPool {
    workers: Vec<Worker>,
    events: Receiver<(usize, Message)>,
    dispatched: HashSet<u64>,
    task_timeout: Option<Duration>,
    failure: Option<RuntimeError>,
}

impl WorkerPool {
    /// Launch every worker and queue init without waiting for readiness.
    pub fn spawn(request: &ControllerRequest) -> Result<Self, RuntimeError> {
        Self::spawn_with_timeouts(request, Duration::from_secs(60), None)
    }

    /// Deadlines are per worker, measured from init or dispatch through the
    /// corresponding Ready or Done. Poll recv_timeout to enforce them.
    pub fn spawn_with_timeouts(
        request: &ControllerRequest,
        startup: Duration,
        task: Option<Duration>,
    ) -> Result<Self, RuntimeError> {
        Self::spawn_in(request, Path::new("."), startup, task)
    }

    /// As in spawn_with_timeouts, with an explicit working directory.
    pub fn spawn_in(
        request: &ControllerRequest,
        cwd: &Path,
        startup: Duration,
        task: Option<Duration>,
    ) -> Result<Self, RuntimeError> {
        if request.workers == 0 {
            return Err(RuntimeError::new(
                None,
                None,
                "at least one worker required",
            ));
        }
        let (sender, events) = mpsc::sync_channel(32);
        let mut workers = Vec::new();
        for index in 0..request.workers {
            let process = Process::spawn(request, cwd, index, sender.clone()).map_err(|error| {
                RuntimeError::new(Some(index), None, format!("worker startup failed: {error}"))
            })?;
            workers.push(Worker {
                process,
                state: State::Starting,
                deadline: Instant::now().checked_add(startup),
                shutdown_written: false,
                eof: false,
            });
        }
        Ok(Self {
            workers,
            events,
            dispatched: HashSet::new(),
            task_timeout: task,
            failure: None,
        })
    }

    /// Reserve the ID for the lifetime of this pool before queueing any bytes.
    /// A lost acknowledgement never makes a task safe to resubmit.
    pub fn dispatch(
        &mut self,
        index: usize,
        task_id: u64,
        path: impl Into<String>,
    ) -> Result<(), RuntimeError> {
        let path = path.into();
        self.reserve(index, Task::new(task_id), Some(&path))?;
        self.send(index, WorkerCommand::Run { task_id, path })
    }

    /// Run immediately, permitting the worker to pause between items.
    pub fn dispatch_adaptive(
        &mut self,
        index: usize,
        task_id: u64,
        path: String,
    ) -> Result<(), RuntimeError> {
        self.reserve(index, Task::adaptive(task_id), Some(&path))?;
        self.send(index, WorkerCommand::RunAdaptive { task_id, path })
    }

    pub fn checkpoint(&mut self, index: usize, task_id: u64) -> Result<&[String], RuntimeError> {
        self.active_task(index, task_id)?
            .checkpoint()
            .ok_or_else(|| RuntimeError::new(Some(index), Some(task_id), "missing checkpoint"))
    }

    pub fn continue_batch(
        &mut self,
        index: usize,
        task_id: u64,
        completed: usize,
    ) -> Result<(), RuntimeError> {
        self.active_task(index, task_id)?
            .resume(completed)
            .map_err(|reason| RuntimeError::new(Some(index), Some(task_id), reason))?;
        self.send(index, WorkerCommand::ContinueBatch { task_id, completed })
    }

    /// Collect without authorization to run. The coordinator compares both
    /// full selections, even when the recipient will only keep a suffix.
    pub fn prepare_batch(
        &mut self,
        index: usize,
        task_id: u64,
        path: String,
        take_from: Option<usize>,
    ) -> Result<(), RuntimeError> {
        self.reserve(index, Task::preparing(task_id), Some(&path))?;
        self.send(
            index,
            WorkerCommand::PrepareBatch {
                task_id,
                path,
                take_from,
            },
        )
    }

    /// Collect once without running tests, returning a Placement manifest.
    pub fn collect_placement(
        &mut self,
        index: usize,
        task_id: u64,
        request: &ControllerRequest,
    ) -> Result<(), RuntimeError> {
        let doctest_modules = request.args.iter().any(|arg| arg == "--doctest-modules");
        self.reserve(index, Task::placement(task_id, doctest_modules), None)?;
        self.send(
            index,
            WorkerCommand::CollectPlacement {
                task_id,
                dist: request.dist.clone(),
                paths: request.paths.clone(),
            },
        )
    }

    /// Execute one complete unit by collection index. The lookahead is
    /// solely for pytest's fixture teardown and cannot be executed yet.
    pub fn run_placement(
        &mut self,
        index: usize,
        task_id: u64,
        indices: Vec<usize>,
        next_index: Option<usize>,
    ) -> Result<(), RuntimeError> {
        self.reserve(index, Task::new(task_id), None)?;
        self.send(
            index,
            WorkerCommand::RunPlacement {
                task_id,
                indices,
                next_index,
            },
        )
    }

    /// Assign the whole unit, with a checkpoint just before its last item.
    pub fn run_placement_deferred(
        &mut self,
        index: usize,
        task_id: u64,
        indices: Vec<usize>,
    ) -> Result<(), RuntimeError> {
        self.reserve(index, Task::deferred_placement(task_id), None)?;
        self.send(
            index,
            WorkerCommand::RunPlacementDeferred { task_id, indices },
        )
    }

    pub fn placement_lookahead(
        &mut self,
        index: usize,
        task_id: u64,
        next_index: Option<usize>,
    ) -> Result<(), RuntimeError> {
        self.active_task(index, task_id)?
            .resolve_lookahead()
            .map_err(|reason| RuntimeError::new(Some(index), Some(task_id), reason))?;
        self.send(
            index,
            WorkerCommand::PlacementLookahead {
                task_id,
                next_index,
            },
        )
    }

    fn reserve(
        &mut self,
        index: usize,
        task: Task,
        path: Option<&str>,
    ) -> Result<(), RuntimeError> {
        let task_id = task.id;
        if let Some(error) = &self.failure {
            return Err(error.clone());
        }
        let error = |message| RuntimeError::new(Some(index), Some(task_id), message);
        let worker = self
            .workers
            .get_mut(index)
            .ok_or_else(|| error("unknown worker"))?;
        if !matches!(worker.state, State::Idle) {
            return Err(error("worker is not idle"));
        }
        if path == Some("") {
            return Err(error("empty task path"));
        }
        if !self.dispatched.insert(task_id) {
            return Err(error("task ID already dispatched"));
        }
        worker.state = State::Running(task);
        worker.deadline = self
            .task_timeout
            .and_then(|timeout| Instant::now().checked_add(timeout));
        Ok(())
    }

    pub fn release_batch(
        &mut self,
        donor: usize,
        task_id: u64,
        transfer_id: u64,
        recipient: usize,
        nodeids: Vec<String>,
    ) -> Result<(), RuntimeError> {
        self.active_task(donor, task_id)?
            .release(&nodeids)
            .map_err(|reason| RuntimeError::new(Some(donor), Some(task_id), reason))?;
        self.send(
            donor,
            WorkerCommand::ReleaseBatch {
                task_id,
                transfer_id,
                recipient,
                nodeids,
            },
        )
    }

    pub fn start_batch(
        &mut self,
        index: usize,
        task_id: u64,
        nodeids: Vec<String>,
    ) -> Result<(), RuntimeError> {
        self.active_task(index, task_id)?
            .start(&nodeids)
            .map_err(|reason| RuntimeError::new(Some(index), Some(task_id), reason))?;
        self.send(index, WorkerCommand::StartBatch { task_id, nodeids })
    }

    fn active_task(&mut self, index: usize, task_id: u64) -> Result<&mut Task, RuntimeError> {
        if let Some(error) = &self.failure {
            return Err(error.clone());
        }
        match self.workers.get_mut(index).map(|w| &mut w.state) {
            Some(State::Running(task)) if task.id == task_id => Ok(task),
            _ => Err(RuntimeError::new(
                Some(index),
                Some(task_id),
                "no matching active task",
            )),
        }
    }

    fn send(&mut self, index: usize, command: WorkerCommand) -> Result<(), RuntimeError> {
        let worker = &self.workers[index];
        if let Err(reason) = worker.process.send(command) {
            let failure = worker.error(index, format!("could not dispatch: {reason}"));
            self.failure = Some(failure.clone());
            return Err(failure);
        }
        Ok(())
    }

    /// Returns None on a caller's poll timeout. A worker deadline expiring is
    /// a fatal error, even if another worker keeps delivering events.
    pub fn recv_timeout(
        &mut self,
        timeout: Duration,
    ) -> Result<Option<(usize, WorkerEvent)>, RuntimeError> {
        if let Some(error) = &self.failure {
            return Err(error.clone());
        }
        let result = self.receive(timeout);
        if let Err(error) = &result {
            self.failure = Some(error.clone());
        }
        result
    }

    fn receive(&mut self, timeout: Duration) -> Result<Option<(usize, WorkerEvent)>, RuntimeError> {
        let start = Instant::now();
        loop {
            let remaining = timeout.saturating_sub(start.elapsed());
            let mut wait = remaining.min(Duration::from_millis(100));
            let now = Instant::now();
            for (index, worker) in self.workers.iter().enumerate() {
                if let Some(deadline) = worker.deadline {
                    if deadline <= now {
                        let what = if worker.task_id().is_some() {
                            "task"
                        } else {
                            "startup"
                        };
                        return Err(worker.error(index, format!("{what} timed out")));
                    }
                    wait = wait.min(deadline - now);
                }
            }
            match self.events.recv_timeout(wait) {
                Ok((index, message)) => {
                    let worker = &mut self.workers[index];
                    let result = match message {
                        Message::Event(event) => {
                            worker.accept(&event).map(|()| Some((index, event)))
                        }
                        Message::Error(message) => {
                            worker.eof = true;
                            Err(message)
                        }
                        Message::Eof => Err("unexpected worker EOF".into()),
                        Message::ShutdownWritten => Err("unexpected shutdown".into()),
                    };
                    return result.map_err(|reason| worker.error(index, reason));
                }
                Err(RecvTimeoutError::Timeout) => {
                    // A subprocess spawned by a test can keep stdout open past
                    // its parent's exit. Do not depend on EOF to detect a crash.
                    for (index, worker) in self.workers.iter_mut().enumerate() {
                        if worker
                            .process
                            .unexpectedly_exited()
                            .map_err(|error| worker.error(index, error.to_string()))?
                        {
                            return Err(worker.error(index, "unexpected worker exit"));
                        }
                    }
                    if wait == remaining {
                        return Ok(None);
                    }
                }
                Err(RecvTimeoutError::Disconnected) => {
                    return Err(RuntimeError::new(
                        None,
                        None,
                        "worker transport disconnected",
                    ))
                }
            }
        }
    }

    /// Drain startup and teardown, require clean EOF and successful process
    /// exit, and report any late errors. All assignments must already be done.
    pub fn shutdown(self, timeout: Duration) -> Result<(), RuntimeError> {
        self.stop(timeout, false)
    }

    /// Queue shutdown behind accepted work, discard remaining events, and
    /// force-reap stragglers when the shared grace period expires.
    pub fn cancel(self, grace: Duration) -> Result<(), RuntimeError> {
        self.stop(grace, true)
    }

    fn stop(mut self, timeout: Duration, cancel: bool) -> Result<(), RuntimeError> {
        let start = Instant::now();
        let mut failure = self.failure.take();
        let mut pending = HashSet::new();
        for (index, worker) in self.workers.iter_mut().enumerate() {
            match worker.process.unexpectedly_exited() {
                Ok(true) => {
                    failure.get_or_insert_with(|| {
                        worker.error(index, "worker exited before shutdown")
                    });
                    continue;
                }
                Ok(false) => {}
                Err(error) => {
                    failure.get_or_insert_with(|| worker.error(index, error.to_string()));
                }
            }
            if !cancel && worker.task_id().is_some() {
                failure.get_or_insert_with(|| {
                    worker.error(index, "shutdown with task still in flight")
                });
            }
            match worker.process.send(WorkerCommand::Shutdown) {
                Ok(()) => {
                    pending.insert(index);
                }
                Err(error) => {
                    failure.get_or_insert_with(|| {
                        worker.error(index, format!("shutdown failed: {error}"))
                    });
                }
            }
        }
        // Send to everyone before waiting. One bad worker should not prevent
        // survivors from draining their session fixtures.
        while !pending.is_empty() {
            pending.retain(|&index| {
                let worker = &mut self.workers[index];
                if !worker.eof || !worker.shutdown_written {
                    return true;
                }
                match worker.process.try_wait() {
                    Ok(None) => return true,
                    Ok(Some(status)) if status.success() => {}
                    Ok(Some(status)) => {
                        failure.get_or_insert_with(|| {
                            worker.error(index, format!("worker exited with {status}"))
                        });
                    }
                    Err(error) => {
                        failure.get_or_insert_with(|| worker.error(index, error.to_string()));
                    }
                }
                false
            });
            let Some(&index) = pending.iter().next() else {
                break;
            };
            let remaining = timeout.saturating_sub(start.elapsed());
            if remaining.is_zero() {
                failure
                    .get_or_insert_with(|| self.workers[index].error(index, "shutdown timed out"));
                break;
            }
            let wait = remaining.min(Duration::from_millis(5));
            match self.events.recv_timeout(wait) {
                Ok((index, message)) => {
                    let worker = &mut self.workers[index];
                    let result = match message {
                        Message::Event(event) => worker.accept(&event),
                        Message::Error(reason) => Err(reason),
                        Message::ShutdownWritten => {
                            worker.shutdown_written = true;
                            Ok(())
                        }
                        // A cancelled, paused worker consumes shutdown in
                        // place of a start grant. It must never emit Done.
                        Message::Eof
                            if matches!(worker.state, State::Idle)
                                || cancel
                                    && matches!(&worker.state, State::Running(task) if task.paused()) =>
                        {
                            worker.eof = true;
                            Ok(())
                        }
                        Message::Eof => Err("unexpected EOF before ready or done".into()),
                    };
                    if let Err(reason) = result {
                        failure.get_or_insert_with(|| worker.error(index, reason));
                        pending.remove(&index);
                    }
                }
                Err(RecvTimeoutError::Timeout) => {}
                Err(RecvTimeoutError::Disconnected) => std::thread::sleep(wait),
            }
        }
        failure.map_or(Ok(()), Err)
    }
}
