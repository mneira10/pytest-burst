use std::fs;
use std::path::PathBuf;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::time::{Duration, Instant};

use burst_runtime::{ControllerRequest, WorkerEvent, WorkerPool};
use serde_json::{json, Value};

const WAIT: Duration = Duration::from_secs(10);

struct Fixture(PathBuf);

impl Fixture {
    fn new() -> Self {
        static NEXT: AtomicUsize = AtomicUsize::new(0);
        let root = std::env::temp_dir().join(format!(
            "burst-runtime-{}-{}",
            std::process::id(),
            NEXT.fetch_add(1, Ordering::Relaxed)
        ));
        fs::create_dir(&root).unwrap();
        let package = root.join("pytest_burst");
        fs::create_dir(&package).unwrap();
        fs::write(package.join("__init__.py"), "").unwrap();
        fs::write(package.join("worker.py"), include_str!("worker.py")).unwrap();
        Self(root)
    }

    fn request(&self, mode: &str, workers: usize) -> ControllerRequest {
        ControllerRequest {
            python: std::env::var("BURST_TEST_PYTHON")
                .unwrap_or_else(|_| if cfg!(windows) { "python" } else { "python3" }.into()),
            workers,
            testrun_uid: "runtime-δοκιμή".into(),
            args: vec![mode.into(), workers.to_string()],
            ..Default::default()
        }
    }

    fn spawn(&self, mode: &str, workers: usize) -> WorkerPool {
        WorkerPool::spawn_in(&self.request(mode, workers), &self.0, WAIT, None).unwrap()
    }

    fn events(&self, events: &[Value]) {
        let lines: String = events.iter().map(|event| format!("{event}\n")).collect();
        fs::write(self.0.join("script"), lines).unwrap();
    }

    fn assert_reaped(&self) {
        #[cfg(unix)]
        {
            use nix::sys::signal::kill;
            use nix::unistd::Pid;
            let pid = fs::read_to_string(self.0.join("gw0"))
                .unwrap()
                .parse()
                .unwrap();
            assert_eq!(
                kill(Pid::from_raw(pid), None),
                Err(nix::errno::Errno::ESRCH)
            );
        }
    }
}

impl Drop for Fixture {
    fn drop(&mut self) {
        fs::remove_dir_all(&self.0).unwrap();
    }
}

fn next(pool: &mut WorkerPool) -> (usize, WorkerEvent) {
    pool.recv_timeout(WAIT).unwrap().expect("event timeout")
}

fn ready(pool: &mut WorkerPool) -> usize {
    let (worker, event) = next(pool);
    assert_eq!(event, WorkerEvent::Ready);
    worker
}

fn complete(pool: &mut WorkerPool, worker: usize, task_id: u64, code: i32) -> Vec<WorkerEvent> {
    let mut events = Vec::new();
    loop {
        let (index, event) = next(pool);
        assert_eq!(worker, index);
        assert_eq!(event.task_id(), Some(task_id));
        if let WorkerEvent::Done { exitstatus, .. } = event {
            assert_eq!(exitstatus, code);
            return events;
        }
        events.push(event);
    }
}

#[test]
fn workers_progress_independently_and_task_ids_never_change_owners() {
    let fixture = Fixture::new();
    let mut pool = fixture.spawn("slow", 2);
    assert!(pool.dispatch(0, 1, "early").is_err());
    assert_eq!(ready(&mut pool), 1);
    assert!(pool
        .recv_timeout(Duration::from_millis(5))
        .unwrap()
        .is_none());
    let path = "тест cart.py::test_cart[⏳]";
    pool.dispatch(1, u64::MAX, path).unwrap();
    assert!(pool.dispatch(1, 1, "busy").is_err());
    assert_eq!(complete(&mut pool, 1, u64::MAX, 0).len(), 4);

    fs::write(fixture.0.join("release"), "").unwrap();
    assert_eq!(ready(&mut pool), 0);
    assert!(pool.dispatch(0, u64::MAX, path).is_err());
    fs::remove_file(fixture.0.join("release")).unwrap();
    pool.dispatch(0, 1, "block").unwrap();
    assert!(pool.dispatch(1, 1, "duplicate").is_err());
    pool.dispatch(1, 2, "next").unwrap();
    complete(&mut pool, 1, 2, 0);
    fs::write(fixture.0.join("release"), "").unwrap();
    complete(&mut pool, 0, 1, 0);
    pool.shutdown(WAIT).unwrap();
    assert_eq!(
        fs::read_to_string(fixture.0.join("gw0.runs"))
            .unwrap()
            .lines()
            .collect::<Vec<_>>(),
        ["1 block"]
    );
    assert_eq!(
        fs::read_to_string(fixture.0.join("gw1.runs"))
            .unwrap()
            .lines()
            .collect::<Vec<_>>(),
        [format!("{} {path}", u64::MAX), "2 next".into()]
    );
    assert!(fixture.0.join("gw0.closed").exists());
    assert!(fixture.0.join("gw1.closed").exists());
}

#[test]
fn detects_missing_duplicate_and_stale_acknowledgements() {
    for mode in ["duplicate-ready", "missing-ready"] {
        let fixture = Fixture::new();
        let pool = fixture.spawn(mode, 1);
        let error = pool.shutdown(WAIT).unwrap_err();
        assert!(error.message.contains("ready"), "{error}");
    }
    let collected = json!({"type":"collected","task_id":1,"nodeids":[]});
    let done = json!({"type":"done","task_id":1,"exitstatus":5});
    for events in [
        vec![done.clone()],
        vec![collected.clone(), collected.clone()],
        vec![json!({"type":"collected","task_id":0,"nodeids":[]})],
        vec![
            collected.clone(),
            json!({"type":"done","task_id":2,"exitstatus":0}),
        ],
    ] {
        assert_rejected(&events);
    }
    let fixture = Fixture::new();
    let mut pool = fixture.spawn("normal", 1);
    ready(&mut pool);
    fixture.events(&[collected, done.clone(), done]);
    pool.dispatch(0, 1, "script").unwrap();
    complete(&mut pool, 0, 1, 5);
    assert!(pool.shutdown(WAIT).unwrap_err().message.contains("idle"));
}

fn assert_rejected(events: &[Value]) {
    let fixture = Fixture::new();
    let mut pool = fixture.spawn("normal", 1);
    ready(&mut pool);
    fixture.events(events);
    pool.dispatch(0, 1, "script").unwrap();
    for _ in events {
        match pool.recv_timeout(WAIT) {
            Ok(Some(_)) => continue,
            Err(error) => {
                assert_eq!((error.worker, error.task_id), (Some(0), Some(1)));
                assert!(pool.dispatch(0, 2, "retry").is_err());
                return;
            }
            Ok(None) => panic!("timeout for {events:?}"),
        }
    }
    panic!("accepted {events:?}");
}

fn report(index: usize, when: &str, outcome: &str) -> Value {
    json!({"type":"report","task_id":1,"item_index":index,
        "data":{"_report_type":"TestReport","nodeid":"a","when":when,"outcome":outcome}})
}

#[test]
fn reconciles_repeated_items_setup_failures_skips_and_xfail() {
    let fixture = Fixture::new();
    let mut pool = fixture.spawn("normal", 1);
    ready(&mut pool);
    let mut xfail = report(2, "call", "skipped");
    xfail["data"]["wasxfail"] = json!("expected");
    fixture.events(&[
        json!({"type":"collected","task_id":1,"nodeids":["a","a","a"]}),
        report(0, "setup", "failed"),
        report(0, "teardown", "passed"),
        report(1, "setup", "skipped"),
        report(1, "teardown", "passed"),
        report(2, "setup", "passed"),
        xfail.clone(),
        report(2, "teardown", "passed"),
        json!({"type":"done","task_id":1,"exitstatus":1}),
    ]);
    pool.dispatch(0, 1, "script").unwrap();
    let events = complete(&mut pool, 0, 1, 1);
    assert_eq!(events.len(), 8);
    assert_eq!(serde_json::to_value(&events[6]).unwrap(), xfail);
    pool.shutdown(WAIT).unwrap();
}

#[test]
fn reconciles_collection_errors_and_module_skips() {
    let fixture = Fixture::new();
    let mut pool = fixture.spawn("normal", 1);
    ready(&mut pool);
    for (id, outcome, status) in [(1, "failed", 2), (2, "skipped", 5)] {
        fixture.events(&[
            json!({"type":"collected","task_id":id,"nodeids":[]}),
            json!({"type":"collect_report","task_id":id,"data":{"nodeid":"file.py","outcome":outcome,"_report_type":"CollectReport"}}),
            json!({"type":"done","task_id":id,"exitstatus":status}),
        ]);
        pool.dispatch(0, id, "script").unwrap();
        assert_eq!(complete(&mut pool, 0, id, status).len(), 2);
    }
    pool.shutdown(WAIT).unwrap();
}

#[test]
fn rejects_ambiguous_results_even_if_the_total_report_count_matches() {
    let collected = json!({"type":"collected","task_id":1,"nodeids":["a"]});
    let setup = report(0, "setup", "passed");
    let call = report(0, "call", "passed");
    let teardown = report(0, "teardown", "passed");
    let done = json!({"type":"done","task_id":1,"exitstatus":0});
    let mut bad_id = setup.clone();
    bad_id["data"]["nodeid"] = json!("wrong");
    let mut unindexed = setup.clone();
    unindexed.as_object_mut().unwrap().remove("item_index");
    for tail in [
        vec![done.clone()],
        vec![bad_id],
        vec![report(0, "setup", "unknown")],
        vec![call.clone()],
        vec![setup.clone(), teardown.clone()],
        vec![setup.clone(), call.clone(), call.clone()],
        vec![setup.clone(), call.clone(), done.clone()],
        vec![report(0, "setup", "skipped"), call.clone()],
        vec![
            setup.clone(),
            report(0, "call", "failed"),
            teardown.clone(),
            done,
        ],
        vec![setup.clone(), call, teardown.clone(), teardown.clone()],
    ] {
        let mut events = vec![collected.clone()];
        events.extend(tail);
        assert_rejected(&events);
    }
    let repeated = json!({"type":"collected","task_id":1,"nodeids":["a","a"]});
    assert_rejected(&[repeated.clone(), unindexed]);
    assert_rejected(&[repeated, report(0, "setup", "skipped"), teardown, setup]);
}

#[test]
fn protocol_noise_truncation_worker_errors_and_crashes_fail_closed() {
    for path in ["noise", "invalid", "truncated", "crash", "error"] {
        let fixture = Fixture::new();
        fs::write(fixture.0.join("noise"), "test wrote to stdout\n").unwrap();
        fs::write(fixture.0.join("invalid"), [0xff, b'\n']).unwrap();
        let mut pool = fixture.spawn("normal", 1);
        ready(&mut pool);
        pool.dispatch(0, 1, path).unwrap();
        let error = pool.recv_timeout(WAIT).unwrap_err();
        assert_eq!(error.task_id, Some(1));
        assert!(pool.dispatch(0, 1, "retry").is_err());
        drop(pool);
        fixture.assert_reaped();
    }
    let fixture = Fixture::new();
    let mut pool = fixture.spawn("stderr", 1);
    ready(&mut pool);
    pool.shutdown(WAIT).unwrap();
}

#[test]
fn cancellation_drains_startup_and_accepted_tasks() {
    for during_init in [true, false] {
        let fixture = Fixture::new();
        let mut pool = fixture.spawn("normal", 1);
        if !during_init {
            ready(&mut pool);
            pool.dispatch(0, 7, "file.py").unwrap();
        }
        pool.cancel(WAIT).unwrap();
        assert!(fixture.0.join("gw0.closed").exists());
        fixture.assert_reaped();
    }
}

#[test]
fn shutdown_checks_late_errors_process_status_and_deadlines() {
    for (mode, expected) in [
        ("late-error", "fixture"),
        ("bad-exit", "7"),
        ("hang", "timed out"),
    ] {
        let fixture = Fixture::new();
        let mut pool = fixture.spawn(mode, 1);
        ready(&mut pool);
        let timeout = if mode == "hang" {
            Duration::from_millis(100)
        } else {
            WAIT
        };
        let error = pool.shutdown(timeout).unwrap_err();
        assert!(error.message.contains(expected), "{error}");
        fixture.assert_reaped();
    }
}

#[test]
fn worker_deadlines_survive_polling_and_cancel_reaps_unresponsive_processes() {
    let fixture = Fixture::new();
    let mut pool = WorkerPool::spawn_in(
        &fixture.request("normal", 1),
        &fixture.0,
        WAIT,
        Some(Duration::from_millis(150)),
    )
    .unwrap();
    ready(&mut pool);
    pool.dispatch(0, 42, "block").unwrap();
    assert!(pool.recv_timeout(Duration::ZERO).unwrap().is_none());
    let error = pool.recv_timeout(WAIT).unwrap_err();
    assert_eq!(error.task_id, Some(42));
    assert!(error.message.contains("timed out"));
    assert!(pool.cancel(Duration::from_millis(50)).is_err());
    fixture.assert_reaped();
}

#[test]
fn an_unread_init_larger_than_a_pipe_does_not_block_spawn_or_cancellation() {
    let fixture = Fixture::new();
    fs::write(fixture.0.join("block-init"), "").unwrap();
    let mut request = fixture.request("normal", 1);
    request.args.push("x".repeat(1024 * 1024));
    let start = Instant::now();
    let mut pool =
        WorkerPool::spawn_in(&request, &fixture.0, Duration::from_millis(300), None).unwrap();
    let error = pool.recv_timeout(WAIT).unwrap_err();
    assert!(error.message.contains("startup timed out"), "{error}");
    drop(pool);
    assert!(start.elapsed() < WAIT);
}

#[test]
#[ignore = "requires pytest in BURST_TEST_PYTHON"]
fn accepts_real_pytest_serialization() {
    let fixture = Fixture::new();
    fs::write(
        fixture.0.join("test_actual.py"),
        r#"
import pytest

@pytest.mark.skip(reason="setup skip")
def test_skip(): pass

@pytest.mark.xfail(reason="call skip")
def test_xfail(): assert False

def test_skip_call(): pytest.skip("skip")

def test_fail():
    print("captured output")
    assert False
"#,
    )
    .unwrap();
    let run = std::process::Command::new(fixture.request("normal", 1).python)
        .args(["-c", include_str!("pytest_reports.py")])
        .current_dir(&fixture.0)
        .env("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
        .output()
        .unwrap();
    assert!(
        run.status.success(),
        "{}",
        String::from_utf8_lossy(&run.stderr)
    );
    let mut pool = fixture.spawn("normal", 1);
    ready(&mut pool);
    pool.dispatch(0, 1, "script").unwrap();
    let reports = complete(&mut pool, 0, 1, 1);
    assert_eq!(reports.len(), 12);
    assert!(reports.iter().any(
        |event| matches!(event, WorkerEvent::Report { data, .. } if data["wasxfail"] == "call skip")
    ));
    assert!(reports.iter().any(|event| matches!(event, WorkerEvent::Report { data, .. } if data["sections"].to_string().contains("captured output"))));
    pool.shutdown(WAIT).unwrap();
}

#[test]
fn crash_stops_dispatch_and_surviving_worker_still_tears_down() {
    let fixture = Fixture::new();
    let mut pool = fixture.spawn("normal", 2);
    assert_ne!(ready(&mut pool), ready(&mut pool));
    pool.dispatch(0, 20, "crash").unwrap();
    let error = pool.recv_timeout(WAIT).unwrap_err();
    assert_eq!(error.task_id, Some(20));
    assert!(pool.dispatch(1, 20, "retry").is_err());
    assert!(pool.dispatch(1, 21, "new").is_err());
    assert!(pool.cancel(WAIT).is_err());
    assert!(fixture.0.join("gw1.closed").exists());
    assert!(!fixture.0.join("gw1.runs").exists());
    fixture.assert_reaped();
}

#[test]
#[cfg(all(target_os = "linux", not(target_env = "uclibc")))]
fn crash_does_not_wait_for_a_descendant_holding_both_pipes() {
    let fixture = Fixture::new();
    let mut pool = fixture.spawn("normal", 1);
    ready(&mut pool);
    pool.dispatch(0, 33, "inherited-pipes").unwrap();
    let error = pool.recv_timeout(Duration::from_secs(3)).unwrap_err();
    assert_eq!(error.task_id, Some(33));
    let start = Instant::now();
    assert!(pool.cancel(WAIT).is_err());
    fixture.assert_reaped();
    let pid = fs::read_to_string(fixture.0.join("descendant")).unwrap();
    // An orphan may remain briefly as a zombie until init collects it.
    while let Ok(status) = fs::read_to_string(format!("/proc/{pid}/stat")) {
        if status.contains(") Z ") {
            break;
        }
        assert!(start.elapsed() < Duration::from_secs(3), "{status}");
        std::thread::sleep(Duration::from_millis(10));
    }
    assert!(start.elapsed() < WAIT);
}

#[test]
fn reports_invalid_configuration_and_rejects_incomplete_shutdown() {
    let fixture = Fixture::new();
    let mut request = fixture.request("normal", 0);
    assert!(WorkerPool::spawn(&request).is_err());
    request.workers = 1;
    request.python = fixture.0.join("missing-python").display().to_string();
    assert!(WorkerPool::spawn(&request).is_err());
    let mut pool = fixture.spawn("normal", 1);
    ready(&mut pool);
    assert!(pool.dispatch(1, 0, "bad index").is_err());
    pool.dispatch(0, 0, "file.py").unwrap();
    assert_eq!(pool.shutdown(WAIT).unwrap_err().task_id, Some(0));
    fixture.assert_reaped();
}
