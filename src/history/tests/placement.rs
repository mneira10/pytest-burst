use std::fs;
use std::time::Duration;

use super::Project;
use crate::history::loadfile::{Sources, Timings};
use serde_json::json;

const TARGETS: [&str; 3] = ["test_a.py::test_x[secret::case]", "test_b.py", "test_c.py"];
const FILE: &str = "loadfile.json";

fn sources(project: &Project, targets: &[&str], scope: &str) -> Option<Sources> {
    let args = targets
        .iter()
        .copied()
        .map(String::from)
        .collect::<Vec<_>>();
    Sources::load(project.0.clone(), scope, 2, &project.0, &args)
}

fn bind(project: &Project, sources: Sources, ids: [&str; 6]) -> Option<Timings> {
    let items = ids
        .into_iter()
        .zip(['a', 'b', 'c', 'a', 'b', 'c'])
        .map(|(id, name)| {
            let path = project.0.join(format!("test_{name}.py"));
            (id.into(), Some(path.to_str().unwrap().into()))
        })
        .collect::<Vec<_>>();
    sources.bind(&items, &[vec![0, 3], vec![1, 4], vec![2, 5]])
}

const IDS: [&str; 6] = ["same", "b", "c", "same", "other", "last"];

fn load(project: &Project) -> Timings {
    bind(project, sources(project, &TARGETS, "scope").unwrap(), IDS).unwrap()
}

fn save(project: &Project) {
    let mut timings = load(project);
    for (first, ms) in [(2, 400), (0, 700), (1, 500)] {
        timings.finish(first, Duration::from_millis(ms));
    }
    timings.publish();
}

#[test]
fn loadfile_is_separate_from_streaming_in_both_directions() {
    let project = Project::new();
    let streaming = project.0.join(super::FILE);
    let path = project.0.join(FILE);
    let original = br#"{"version":1,"entries":[[12,34]]}"#;
    fs::write(&streaming, original).unwrap();
    assert!(load(&project).estimates.is_none());
    save(&project);
    assert_eq!(fs::read(&streaming).unwrap(), original);
    let previous = fs::read_to_string(&path).unwrap();
    for private in ["test_a", "scope", "secret", "same", "last"] {
        assert!(!previous.contains(private));
    }
    super::publish(&project.0, vec![(5, 6)]).unwrap();
    assert_eq!(super::read(&streaming), [(5, 6), (12, 34)]);
    assert_eq!(fs::read_to_string(&path).unwrap(), previous);
    let estimates = vec![700_000_000, 500_000_000, 400_000_000];
    assert_eq!(load(&project).estimates, Some(estimates.clone()));
    let mut aliases = TARGETS;
    aliases[0] = "./test_a.py::test_x[secret::case]";
    let alias = sources(&project, &aliases, "scope").unwrap();
    assert_eq!(
        bind(&project, alias, IDS).unwrap().estimates,
        Some(estimates)
    );
}

#[test]
fn changing_one_source_selector_occurrence_or_scope_invalidates_the_entire_plan() {
    let project = Project::new();
    save(&project);
    let mut targets = TARGETS;
    targets[0] = "test_a.py::test_x[secret::changed]";
    let mut reordered = IDS;
    reordered.swap(1, 4);
    let mut distinct = IDS;
    distinct[3] = "different";
    for (args, scope, ids) in [
        (targets, "scope", IDS),
        (TARGETS, "scope", reordered),
        (TARGETS, "scope", distinct),
        (TARGETS, "other", IDS),
    ] {
        let loaded = sources(&project, &args, scope).unwrap();
        assert!(bind(&project, loaded, ids).unwrap().estimates.is_none());
    }
    fs::write(project.0.join("test_c.py"), "def test_it(): fail").unwrap();
    assert!(load(&project).estimates.is_none());
}

#[test]
fn incomplete_unusable_or_busy_snapshots_never_authorize_a_partial_reorder() {
    let project = Project::new();
    save(&project);
    let path = project.0.join(FILE);
    let saved = fs::read(&path).unwrap();
    let mut incomplete = load(&project);
    incomplete.finish(1, Duration::from_secs(2));
    incomplete.publish();
    assert_eq!(fs::read(&path).unwrap(), saved);
    let lock = fs::File::options()
        .read(true)
        .write(true)
        .open(project.0.join(super::LOCK))
        .unwrap();
    lock.try_lock().unwrap();
    let mut changed = load(&project);
    for first in 0..3 {
        changed.finish(first, Duration::from_secs(1));
    }
    changed.publish();
    assert_eq!(fs::read(&path).unwrap(), saved);
    let snapshot: serde_json::Value = serde_json::from_slice(&saved).unwrap();
    for (name, value) in [
        ("version", json!(2)),
        ("extra", json!(0)),
        ("nanos", json!([1, 2])),
        ("nanos", json!([1, 2, 3, 4])),
        ("nanos", json!([0, 2, 3])),
        ("nanos", json!([1, -1, 3])),
        ("nanos", json!([1, 2, u64::MAX])),
    ] {
        let mut invalid = snapshot.clone();
        invalid[name] = value;
        fs::write(&path, invalid.to_string()).unwrap();
        assert!(load(&project).estimates.is_none());
    }
    for invalid in [
        "{broken".to_owned(),
        snapshot.to_string() + &" ".repeat(4096),
    ] {
        fs::write(&path, invalid).unwrap();
        assert!(load(&project).estimates.is_none());
    }
}

#[test]
fn only_bounded_explicit_files_matching_every_manifest_key_can_train() {
    let project = Project::new();
    for other in [".", "test_a.py", "../test_c.py", "missing.py"] {
        let mut targets = TARGETS;
        targets[2] = other;
        assert!(sources(&project, &targets, "scope").is_none());
    }
    let source = sources(&project, &TARGETS, "scope").unwrap();
    let other = Project::new();
    assert!(bind(&other, source, IDS).is_none());
    let mut large = IDS;
    let id = "x".repeat(1024 * 1024);
    large[1] = &id;
    let source = sources(&project, &TARGETS, "scope").unwrap();
    assert!(bind(&project, source, large).is_none());
    #[cfg(unix)]
    {
        let link = project.0.join("alias.py");
        std::os::unix::fs::symlink(other.0.join("test_c.py"), &link).unwrap();
        let mut alias = TARGETS;
        alias[2] = "alias.py";
        assert!(sources(&project, &alias, "scope").is_none());
    }
    fs::write(project.0.join("test_c.py"), vec![0; 1024 * 1024]).unwrap();
    assert!(sources(&project, &TARGETS, "scope").is_none());
}
