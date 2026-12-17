use std::io::{self, BufRead, BufReader, Read, Write};
use std::path::Path;
use std::process::{Child, Command, ExitStatus, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{self, Sender, SyncSender};
use std::sync::Arc;
use std::thread;

use crate::{worker_id, ControllerRequest, WorkerCommand, WorkerEvent};

pub(crate) enum Message {
    Event(WorkerEvent),
    Error(String),
    ShutdownWritten,
    Eof,
}

type Output = SyncSender<(usize, Message)>;

/// Pipes can block independently (including on a large init). Only the pool
/// owns the child, so a stalled pipe never prevents cancellation or reaping.
pub(crate) struct Process {
    child: Child,
    input: Sender<WorkerCommand>,
    reaped: bool,
}

impl Process {
    pub fn spawn(
        request: &ControllerRequest,
        cwd: &Path,
        index: usize,
        output: Output,
    ) -> io::Result<Self> {
        let mut command = Command::new(&request.python);
        command
            .args(["-m", "pytest_burst.worker"])
            .current_dir(cwd)
            .env("PYTEST_BURST_WORKER", "1")
            .env("PYTEST_XDIST_WORKER", worker_id(index))
            .env("PYTEST_XDIST_WORKER_COUNT", request.workers.to_string())
            .env("PYTEST_XDIST_TESTRUNUID", &request.testrun_uid)
            .env("PYTHONIOENCODING", "utf-8")
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::inherit());
        #[cfg(unix)]
        {
            use std::os::unix::process::CommandExt;
            command.process_group(0);
        }

        let (input, commands) = mpsc::channel();
        let mut process = Self {
            child: command.spawn()?,
            input,
            reaped: false,
        };
        let stdout = process.child.stdout.take().expect("piped stdout");
        let mut stdin = process.child.stdin.take().expect("piped stdin");
        let events = output.clone();
        // EOF observed before shutdown is a crash, even when it is still
        // queued by the time the coordinator starts draining the pool.
        let closing = Arc::new(AtomicBool::new(false));
        let shutting_down = closing.clone();
        thread::Builder::new()
            .name(format!("burst-read-{index}"))
            .spawn(move || {
                let mut reader = BufReader::new(stdout);
                loop {
                    let message = match read_event(&mut reader) {
                        Ok(Some(event)) => Message::Event(event),
                        Ok(None) if closing.load(Ordering::Acquire) => Message::Eof,
                        Ok(None) => Message::Error("unexpected worker EOF".into()),
                        Err(error) => Message::Error(format!("invalid worker output: {error}")),
                    };
                    let terminal = !matches!(message, Message::Event(_));
                    if events.send((index, message)).is_err() || terminal {
                        break;
                    }
                }
            })?;
        thread::Builder::new()
            .name(format!("burst-write-{index}"))
            .spawn(move || {
                for command in commands {
                    if matches!(command, WorkerCommand::Shutdown) {
                        shutting_down.store(true, Ordering::Release);
                    }
                    if let Err(error) = write_command(&mut stdin, &command) {
                        let message = Message::Error(format!("worker input failed: {error}"));
                        let _ = output.send((index, message));
                        break;
                    }
                    if matches!(command, WorkerCommand::Shutdown) {
                        let _ = output.send((index, Message::ShutdownWritten));
                        break;
                    }
                }
            })?;
        let mut args = request.args.clone();
        if let Some(base) = &request.basetemp {
            let directory = Path::new(base).join(format!("popen-{}", worker_id(index)));
            args.push(format!("--basetemp={}", directory.display()));
        }
        process.send(WorkerCommand::Init { args })?;
        Ok(process)
    }

    pub fn send(&self, command: WorkerCommand) -> io::Result<()> {
        self.input
            .send(command)
            .map_err(|_| io::ErrorKind::BrokenPipe.into())
    }

    /// Leave a crashed leader unreaped until Drop can kill its process group.
    /// This prevents PID reuse while cleaning up inherited pipes on Linux.
    #[cfg(all(target_os = "linux", not(target_env = "uclibc")))]
    pub fn unexpectedly_exited(&mut self) -> io::Result<bool> {
        use nix::sys::wait::{waitid, Id, WaitPidFlag, WaitStatus};
        use nix::unistd::Pid;
        let id = Id::Pid(Pid::from_raw(self.child.id() as i32));
        let flags = WaitPidFlag::WEXITED | WaitPidFlag::WNOHANG | WaitPidFlag::WNOWAIT;
        Ok(waitid(id, flags)? != WaitStatus::StillAlive)
    }

    #[cfg(not(all(target_os = "linux", not(target_env = "uclibc"))))]
    pub fn unexpectedly_exited(&mut self) -> io::Result<bool> {
        Ok(self.try_wait()?.is_some())
    }

    pub fn try_wait(&mut self) -> io::Result<Option<ExitStatus>> {
        let status = self.child.try_wait()?;
        if status.is_some() {
            self.reaped = true;
        }
        Ok(status)
    }
}

impl Drop for Process {
    fn drop(&mut self) {
        if self.reaped {
            return;
        }
        #[cfg(unix)]
        {
            use nix::sys::signal::{killpg, Signal};
            use nix::unistd::Pid;
            // A test may leave a descendant holding a copy of a pipe open.
            let _ = killpg(Pid::from_raw(self.child.id() as i32), Signal::SIGKILL);
        }
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

fn read_event(reader: &mut impl BufRead) -> io::Result<Option<WorkerEvent>> {
    const MAX_LINE: u64 = 64 * 1024 * 1024;
    let mut line = Vec::new();
    let size = reader.take(MAX_LINE + 1).read_until(b'\n', &mut line)?;
    if size == 0 {
        return Ok(None);
    }
    if size as u64 > MAX_LINE {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "event exceeds 64 MiB",
        ));
    }
    if line.last() != Some(&b'\n') {
        return Err(io::Error::new(
            io::ErrorKind::UnexpectedEof,
            "unterminated event",
        ));
    }
    Ok(Some(serde_json::from_slice(&line)?))
}

fn write_command(writer: &mut impl Write, command: &WorkerCommand) -> io::Result<()> {
    let mut line = serde_json::to_vec(command)?;
    line.push(b'\n');
    writer.write_all(&line)?;
    writer.flush()
}
