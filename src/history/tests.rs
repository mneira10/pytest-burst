use super::*;
use burst_discovery::{discover, Config};
use burst_scheduler::{Affinity, Scheduler};
use std::sync::atomic::{AtomicUsize, Ordering};

struct Project(PathBuf);

impl Project {
    fn new() -> Self {
        static NEXT: AtomicUsize = AtomicUsize::new(0);
        let dir = env::temp_dir().join(format!(
            "burst-history-{}-{}",
            std::process::id(),
            NEXT.fetch_add(1, Ordering::Relaxed)
        ));
        fs::create_dir(&dir).unwrap();
        for name in ["test_a.py", "test_b.py", "test_c.py"] {
            fs::write(dir.join(name), "def test_it(): pass").unwrap();
        }
        Self(dir)
    }

    fn file(&self, arg: &str) -> Candidate {
        let mut config = Config::new(&self.0);
        config.paths.push(arg.into());
        discover(config).unwrap().next().unwrap().unwrap()
    }

    fn load(&self) -> History {
        History::load(self.0.clone(), "scope".into())
    }
}

impl Drop for Project {
    fn drop(&mut self) {
        fs::remove_dir_all(&self.0).unwrap();
    }
}

#[test]
fn successful_timings_drive_order_and_load_independently_of_affinity() {
    let project = Project::new();
    let files = ["test_a.py", "test_b.py", "test_c.py"].map(|arg| project.file(arg));
    let mut cold = project.load();
    let mut scheduler = Scheduler::new(2).unwrap();
    for (i, file) in files.iter().enumerate() {
        let estimate = cold.estimate(i as u64, file);
        assert_eq!(estimate, None);
        assert_eq!(scheduler.enqueue(i as u64, estimate, None), Ok(i % 2));
    }
    // Completions need not arrive in admission order.
    for (id, ms) in [(1, 5), (0, 100), (2, 50)] {
        cold.finish(id, 0, Duration::from_millis(ms));
    }
    cold.save();

    let mut repeat = project.load();
    let mut scheduler = Scheduler::new(2).unwrap();
    let mut pinned = Scheduler::new(2).unwrap();
    let group = Some(Affinity::Strict("group".into()));
    for (i, file) in files.iter().enumerate() {
        let id = i as u64 + 10;
        let estimate = repeat.estimate(id, file);
        assert_eq!(scheduler.enqueue(id, estimate, None), Ok([0, 1, 1][i]));
        assert_eq!(pinned.enqueue(id, estimate, group.clone()), Ok(0));
    }
    assert_eq!(scheduler.next(1).unwrap().unwrap().id, 12);
    assert_eq!(pinned.next(1), Ok(None));
    assert_eq!(pinned.next(0).unwrap().unwrap().id, 10);
}

#[test]
fn keys_cover_content_normalized_path_full_selector_and_selection_settings() {
    let project = Project::new();
    let arg = "./test_a.py::test_it[secret::case]";
    let mut cold = project.load();
    cold.estimate(0, &project.file(arg));
    cold.finish(0, 0, Duration::from_secs(7));
    cold.save();
    let json = fs::read_to_string(project.0.join(FILE)).unwrap();
    assert!(!json.contains("test_a") && !json.contains("secret"));

    let mut repeat = project.load();
    assert_eq!(
        repeat.estimate(1, &project.file(&arg[2..])),
        Some(Duration::from_secs(7))
    );
    for other in [
        "test_a.py",
        "test_b.py::test_it[secret::case]",
        "test_a.py::test_it[secret::other]",
    ] {
        assert_eq!(repeat.estimate(2, &project.file(other)), None);
    }
    repeat.scope = "another selection".into();
    assert_eq!(repeat.estimate(3, &project.file(arg)), None);

    let queued = project.file(arg);
    fs::write(&queued.path, "def test_it(): fail").unwrap();
    assert_eq!(project.load().estimate(4, &project.file(arg)), None);
    // Even a cache hit on a queued file cannot authorize stale work.
    assert!(project.load().estimate(5, &queued).is_some());
    assert!(queued.validate().is_err());
}

#[test]
fn failed_empty_and_unfinished_files_do_not_overwrite_last_success() {
    let project = Project::new();
    let file = project.file("test_a.py");
    let mut first = project.load();
    first.estimate(0, &file);
    first.finish(0, 0, Duration::from_nanos(9));
    first.save();
    for status in 1..=5 {
        let mut run = project.load();
        run.estimate(1, &file);
        run.finish(1, status, Duration::from_secs(8));
        run.estimate(2, &project.file("test_b.py"));
        run.save();
    }
    let mut last = project.load();
    assert_eq!(last.estimate(0, &file), Some(Duration::from_nanos(9)));
    assert_eq!(last.estimate(1, &project.file("test_b.py")), None);
}

#[test]
fn unavailable_or_invalid_snapshots_are_cold_and_bounded() {
    let project = Project::new();
    let file = project.0.join(FILE);
    for invalid in [
        r#"{"version":1,"entries":[[1,2]"#,
        r#"{"version":2,"entries":[[1,2]]}"#,
        r#"{"version":1,"entries":[[1,2],[1,3]]}"#,
        r#"{"version":1,"entries":[[1,2],[2,0]]}"#,
    ] {
        fs::write(&file, invalid).unwrap();
        assert!(read(&file).is_empty());
    }
    let mut large = r#"{"version":1,"entries":[[1,2]]}"#.to_owned();
    large.push_str(&" ".repeat(MAX_BYTES as usize));
    fs::write(&file, large).unwrap();
    assert!(read(&file).is_empty());

    let many = (1..=MAX_ENTRIES as u64)
        .map(|key| (key, u64::MAX))
        .collect();
    publish(&project.0, many).unwrap();
    publish(&project.0, vec![(0, 7), (1, 42)]).unwrap();
    let entries = read(&file);
    assert_eq!(entries.len(), MAX_ENTRIES);
    assert_eq!(&entries[..2], &[(0, 7), (1, 42)]);
    assert!(file.metadata().unwrap().len() <= MAX_BYTES);
}

#[test]
fn stale_writers_merge_disjoint_runs_and_busy_writers_skip_publication() {
    let project = Project::new();
    let mut a = project.load();
    let mut b = project.load();
    a.estimate(0, &project.file("test_a.py"));
    b.estimate(0, &project.file("test_b.py"));
    a.finish(0, 0, Duration::from_secs(1));
    b.finish(0, 0, Duration::from_secs(2));
    a.save();
    b.save();
    let path = project.0.join(FILE);
    let both = read(&path);
    assert_eq!(both.len(), 2);

    let lock = File::options()
        .read(true)
        .write(true)
        .open(project.0.join(LOCK))
        .unwrap();
    lock.try_lock().unwrap();
    publish(&project.0, vec![(42, 1)]).unwrap();
    assert_eq!(read(&path), both);
}

#[test]
fn unavailable_reader_leaves_the_whole_run_cold() {
    let (tx, rx) = mpsc::channel();
    assert!(Pending(rx).ready().is_none());
    let project = Project::new();
    assert!(tx.send(project.load()).is_err());
}

#[cfg(unix)]
#[test]
fn never_follow_or_replace_special_cache_paths() {
    let project = Project::new();
    let path = project.0.join(FILE);
    let target = project.0.join("other");
    fs::write(&target, r#"{"version":1,"entries":[[1,2]]}"#).unwrap();
    std::os::unix::fs::symlink(&target, &path).unwrap();
    assert!(read(&path).is_empty());
    publish(&project.0, vec![(3, 4)]).unwrap();
    assert!(path.is_symlink());
    assert_eq!(read(&target), [(1, 2)]);
}

mod placement;
