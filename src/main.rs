mod cli;
mod coordinator;
mod history;
mod outcome;

use std::env;
use std::error::Error;
use std::io::{self, Write};
use std::process;
use std::sync::atomic::{AtomicBool, Ordering};

use burst_runtime::ControllerResponse;
use serde_json::json;

type Result<T> = std::result::Result<T, Box<dyn Error>>;
static INTERRUPTED: AtomicBool = AtomicBool::new(false);

fn send(out: &mut impl Write, message: impl serde::Serialize) -> Result<()> {
    serde_json::to_writer(&mut *out, &message)?;
    out.write_all(b"\n")?;
    out.flush()?;
    Ok(())
}

fn controller(out: &mut impl Write) -> Result<i32> {
    let mut line = String::new();
    io::stdin().read_line(&mut line)?;
    let request = serde_json::from_str(&line)?;
    ctrlc::set_handler(|| INTERRUPTED.store(true, Ordering::Relaxed))?;
    coordinator::run(request, out)
}

fn main() {
    let mut args = env::args_os().skip(1).peekable();
    if args.peek().is_some_and(|arg| arg == "--controller") {
        let mut out = io::stdout().lock();
        let exitstatus = match controller(&mut out) {
            Ok(status) => status,
            Err(error) => {
                let message = json!({"type": "error", "message": error.to_string()});
                if send(&mut out, message).is_err() {
                    eprintln!("burst: {error}");
                    process::exit(outcome::INTERNAL_ERROR);
                }
                outcome::INTERNAL_ERROR
            }
        };
        // The transport exits successfully if the protocol completed.
        // pytest's exit code is carried in the terminal event.
        if let Err(error) = send(&mut out, ControllerResponse::Finished { exitstatus }) {
            eprintln!("burst: failed to send final status: {error}");
            process::exit(outcome::INTERNAL_ERROR);
        }
    } else {
        match cli::launch(args) {
            Ok(status) => process::exit(status),
            Err(error) => {
                eprintln!("burst: could not start pytest: {error}");
                process::exit(outcome::INTERNAL_ERROR);
            }
        }
    }
}
