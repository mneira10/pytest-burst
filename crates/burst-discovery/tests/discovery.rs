use std::fs::{self, File};
use std::path::PathBuf;
use std::sync::atomic::{AtomicUsize, Ordering};

use burst_discovery::{discover, Candidate, Change, Config, DiscoveryError, FileIndex};

struct Suite(PathBuf);

impl Suite {
    fn new(files: &[&str]) -> Self {
        static ID: AtomicUsize = AtomicUsize::new(0);
        let root = std::env::temp_dir().join(format!(
            "burst-discovery-{}-{}",
            std::process::id(),
            ID.fetch_add(1, Ordering::Relaxed)
        ));
        fs::create_dir(&root).unwrap();
        let suite = Self(root);
        for file in files {
            suite.write(file, "def test_one(): pass\n");
        }
        suite
    }

    fn write(&self, file: &str, text: &str) -> PathBuf {
        let path = self.0.join(file);
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        fs::write(&path, text).unwrap();
        path
    }

    fn config(&self, paths: &[&str]) -> Config {
        let mut config = Config::new(&self.0);
        config.paths = paths.iter().map(|p| p.to_string()).collect();
        config
    }

    fn names(&self, config: Config) -> Vec<String> {
        discover(config)
            .unwrap()
            .map(|item| {
                item.unwrap()
                    .path
                    .strip_prefix(&self.0)
                    .unwrap()
                    .to_str()
                    .unwrap()
                    .replace('\\', "/")
            })
            .collect()
    }

    fn changes(&self, index: &mut FileIndex) -> Vec<(String, Change)> {
        index
            .discover(self.config(&[]))
            .unwrap()
            .map(|item| {
                let file = item.unwrap();
                (
                    file.path.file_name().unwrap().to_str().unwrap().to_owned(),
                    file.change.unwrap(),
                )
            })
            .collect()
    }
}

impl Drop for Suite {
    fn drop(&mut self) {
        fs::remove_dir_all(&self.0).unwrap();
    }
}

#[test]
fn first_yield_precedes_traversal_of_later_directories() {
    let suite = Suite::new(&["a/test_first.py", "b/unrelated.py"]);
    let mut scan = discover(suite.config(&[])).unwrap();
    let first = scan.next().unwrap().unwrap();
    assert_eq!(first.path, suite.0.join("a/test_first.py"));
    assert_eq!(first.args, [first.path.to_str().unwrap()]);
    assert_eq!(first.change, None);
    let late = suite.write("b/test_late.py", "");
    assert_eq!(scan.next().unwrap().unwrap().path, late);
    assert!(scan.next().is_none());
}

#[test]
fn traversal_resumes_siblings_after_empty_and_nested_directories() {
    let suite = Suite::new(&["a/sub/test_first.py", "a/test_second.py", "test_last.py"]);
    fs::create_dir(suite.0.join("a/empty")).unwrap();
    assert_eq!(
        suite.names(suite.config(&[])),
        ["a/sub/test_first.py", "a/test_second.py", "test_last.py"]
    );
}

#[test]
fn an_initializer_directory_does_not_make_a_package() {
    let suite = Suite::new(&["0_test.py", "__init__.py/test_nested.py"]);
    assert_eq!(
        suite.names(suite.config(&[])),
        ["0_test.py", "__init__.py/test_nested.py"]
    );
}

#[cfg(unix)]
#[test]
fn ignored_venv_marker_errors_do_not_abort_a_late_directory() {
    use std::os::unix::fs::symlink;

    let suite = Suite::new(&["zz/test_last.py"]);
    let mut expected = Vec::new();
    for index in 0..64 {
        let name = format!("test_{index:02}.py");
        suite.write(&name, "");
        expected.push(name);
    }
    expected.push("zz/test_last.py".into());
    fs::create_dir(suite.0.join("zz/conda-meta")).unwrap();
    for (marker, ignored) in [
        ("zz/conda-meta/history", "zz/conda-meta"),
        ("zz/pyvenv.cfg", "zz/pyvenv.cfg"),
    ] {
        let link = suite.0.join(marker);
        symlink(link.file_name().unwrap(), &link).unwrap();
        let mut config = suite.config(&[]);
        config.ignore = vec![ignored.into()];
        assert_eq!(suite.names(config), expected);

        // Unignored loops still surface when visiting the entry itself.
        let scan = discover(suite.config(&[])).unwrap();
        assert!(matches!(
            scan.last(),
            Some(Err(DiscoveryError::Io { path, .. })) if path == link
        ));
        fs::remove_file(link).unwrap();
    }
}

#[test]
fn wide_packages_keep_initializer_first_and_native_order_across_subdirectories() {
    let suite = Suite::new(&[
        "0.py",
        "Z_upper.py",
        "__init__.py",
        "a/__init__.py",
        "a/1.py",
        "a/東京.py",
        "z_last.py",
    ]);
    let mut expected = vec![
        "__init__.py",
        "0.py",
        "Z_upper.py",
        "a/__init__.py",
        "a/1.py",
        "a/東京.py",
    ]
    .into_iter()
    .map(String::from)
    .collect::<Vec<_>>();
    let mut siblings = Vec::new();
    for i in (0..96).rev() {
        let name = format!("file_{i}.py");
        suite.write(&name, "");
        siblings.push(name);
    }
    siblings.sort();
    expected.extend(siblings);
    expected.push("z_last.py".into());
    let mut config = suite.config(&[]);
    config.python_files = vec!["*.py".into()];
    assert_eq!(suite.names(config), expected);
}

#[test]
fn skipped_siblings_do_not_hide_a_late_doctest_error() {
    let suite = Suite::new(&[
        "test_data/other.txt",
        "test_data/test.py.txt.bak",
        "test_data/test_a.py",
    ]);
    for i in 0..64 {
        suite.write(&format!("test_data/data_{i}.json"), "");
    }
    let problem = suite.write("test_data/test_b.txt", "");
    let mut scan = discover(suite.config(&[])).unwrap();
    assert_eq!(
        scan.next().unwrap().unwrap().path,
        suite.0.join("test_data/test_a.py")
    );
    assert!(matches!(
        scan.next(),
        Some(Err(DiscoveryError::Unsupported { path, reason: "possible doctest file" })) if path == problem
    ));
    assert!(scan.next().is_none());
}

#[test]
fn nested_defaults_and_virtual_environment_markers() {
    let suite = Suite::new(&[
        "test_top.py",
        "tools_test.py",
        "pkg/tests/test_child.py",
        "testcase.py",
        "test_script.sh",
        "conftest.py",
        ".cache/test_hidden.py",
        "build/test_b.py",
        "venv/test_x.py",
        "__pycache__/test_y.py",
        "libs.egg/test_z.py",
        "env/pyvenv.cfg",
        "env/test_env.py",
        "conda/conda-meta/history",
        "conda/test_conda.py",
    ]);
    let mut config = suite.config(&[]);
    assert_eq!(
        suite.names(config.clone()),
        ["pkg/tests/test_child.py", "test_top.py", "tools_test.py"]
    );
    config.collect_in_virtualenv = true;
    assert_eq!(
        suite.names(config),
        [
            "conda/test_conda.py",
            "env/test_env.py",
            "pkg/tests/test_child.py",
            "test_top.py",
            "tools_test.py"
        ]
    );
    assert_eq!(
        suite.names(suite.config(&[".cache", "env"])),
        [".cache/test_hidden.py", "env/test_env.py"]
    );
}

#[test]
fn custom_patterns_and_exclusions_match_whole_paths_or_basenames() {
    let suite = Suite::new(&[
        "tests/a/b/spec_1.py",
        "tests/a/spec_2.py",
        "tests/a/spec_34.py",
        "tests/spec_5.py",
        "tests/a/skip_spec.py",
        "tests/a/keep_spec.py",
        "other/spec_1.py",
        "other/test_default.py",
        "tests/generated/spec_3.py",
        "tests/cache/test_spec.py",
        "tests/test_spec.py",
        "__pycache__/test_spec.py",
        ".hidden/test_spec.py",
        "tests/other_spec.txt",
    ]);
    let mut config = suite.config(&[]);
    config.python_files = vec!["tests/*/spec_?.py".into(), "*_spec.*".into()];
    config.norecursedirs = vec!["tests/gen*".into()];
    config.ignore = vec!["tests/./a/spec_2.py".into(), "tests/cache".into()];
    config.ignore_glob = vec!["*/skip_*".into(), "tests/test_spec.py".into()];
    assert_eq!(
        suite.names(config),
        [
            ".hidden/test_spec.py",
            "tests/a/b/spec_1.py",
            "tests/a/keep_spec.py"
        ]
    );
}

#[test]
fn explicit_files_bypass_patterns_and_keep_exact_node_ids_together() {
    let suite = Suite::new(&[".private/example.py", "other.py", "test_unrelated.txt"]);
    let node = "./.private/example.py::TestCart::test_buy[cart::1/[x] 💳]";
    let second = ".private/../.private/example.py::test_other";
    let mut config = suite.config(&[node, "other.py", second]);
    config.ignore = vec![".private/example.py".into()];
    config.ignore_glob = vec!["*.py".into()];
    config.python_files.clear();
    let scan = discover(config).unwrap();
    assert!(scan.has_grouped_selectors());
    let files = scan.collect::<Result<Vec<_>, _>>().unwrap();
    assert_eq!(files.len(), 2);
    assert_eq!(files[0].args, [node, second]);
    assert_eq!(files[0].path, suite.0.join(".private/example.py"));
    assert_eq!(files[1].args, ["other.py"]);
    assert!(!discover(suite.config(&[node]))
        .unwrap()
        .has_grouped_selectors());
}

#[test]
fn repeated_directories_are_unique_and_ambiguous_roots_fail_before_walking() {
    let suite = Suite::new(&["a/test_a.py", "b/test_b.py", "b/nested/test_c.py"]);
    assert_eq!(
        suite.names(suite.config(&["b", "./b", "a"])),
        ["b/nested/test_c.py", "b/test_b.py", "a/test_a.py"]
    );
    for args in [
        ["b", "b/nested"],
        ["b/test_b.py", "b"],
        ["a", "a/test_a.py::test_one"],
        ["a/test_a.py", "./a/test_a.py"],
        ["a/test_a.py", "a/test_a.py::test_one"],
        ["a/test_a.py::test_one", "./a/test_a.py::test_one"],
    ] {
        assert!(
            matches!(
                discover(suite.config(&args)),
                Err(DiscoveryError::Unsupported { .. })
            ),
            "{args:?}"
        );
    }
}

#[test]
fn uncertain_collection_is_never_silently_dropped() {
    let suite = Suite::new(&[
        "test_a.py",
        "test_docs.txt",
        "sub/example.rst",
        "sub/[test].py",
    ]);
    for arg in [
        "sub::foo",
        "sub/example.rst",
        "sub/[test].py",
        "test_a.py::",
        "missing.py",
    ] {
        assert!(discover(suite.config(&[arg])).is_err(), "{arg}");
    }
    let mut config = suite.config(&[]);
    config.python_files = vec!["test_[ab].py".into()];
    assert!(matches!(
        discover(config),
        Err(DiscoveryError::Unsupported { .. })
    ));
    let mut scan = discover(suite.config(&[])).unwrap();
    assert!(scan.next().unwrap().is_ok());
    assert!(matches!(
        scan.next(),
        Some(Err(DiscoveryError::Unsupported { .. }))
    ));
    assert!(scan.next().is_none());
}

#[test]
fn fingerprints_include_the_partial_chunk_after_full_buffers() {
    let suite = Suite::new(&[]);
    let prefix = "x".repeat(32 * 1024);
    let first = suite.write("test_a.py", &format!("{prefix}a"));
    suite.write("test_b.py", &format!("{prefix}b"));
    let files = discover(suite.config(&[]))
        .unwrap()
        .collect::<Result<Vec<_>, _>>()
        .unwrap();
    assert_ne!(
        files[0].content_fingerprint(),
        files[1].content_fingerprint()
    );
    files[0].validate().unwrap();
    fs::write(first, format!("{prefix}b")).unwrap();
    assert!(matches!(
        files[0].validate(),
        Err(DiscoveryError::Changed(_))
    ));
}

#[test]
fn index_rechecks_content_even_when_size_and_modification_time_match() {
    let suite = Suite::new(&["test_a.py", "test_b.py", "test_c.py"]);
    let mut index = FileIndex::default();
    let files = index
        .discover(suite.config(&[]))
        .unwrap()
        .collect::<Result<Vec<_>, _>>()
        .unwrap();
    assert!(files.iter().all(|f| f.change == Some(Change::Added)));
    for file in &files {
        file.validate().unwrap();
    }
    let original = fs::metadata(&files[0].path).unwrap();
    let path = suite.write("test_a.py", "def test_two(): pass\n");
    assert_eq!(original.len(), fs::metadata(&path).unwrap().len());
    File::options()
        .write(true)
        .open(path)
        .unwrap()
        .set_modified(original.modified().unwrap())
        .unwrap();
    fs::remove_file(&files[1].path).unwrap();
    suite.write("test_d.py", "");
    assert!(matches!(
        files[0].validate(),
        Err(DiscoveryError::Changed(_))
    ));
    assert!(matches!(
        files[1].validate(),
        Err(DiscoveryError::Io { .. })
    ));
    files[2].validate().unwrap();

    assert_eq!(
        suite.changes(&mut index),
        [
            ("test_a.py".into(), Change::Modified),
            ("test_c.py".into(), Change::Unchanged),
            ("test_d.py".into(), Change::Added),
        ]
    );
    assert_eq!(index.removed(), &[suite.0.join("test_b.py")]);
    assert!(suite
        .changes(&mut index)
        .iter()
        .all(|(_, change)| *change == Change::Unchanged));
    assert!(index.removed().is_empty());
}

#[test]
fn failed_and_abandoned_scans_do_not_publish_partial_history() {
    let suite = Suite::new(&["test_a.py", "test_b.py"]);
    let mut index = FileIndex::default();
    suite.changes(&mut index);
    fs::remove_file(suite.0.join("test_b.py")).unwrap();
    suite.write("test_a.py", "changed");
    let mut scan = index.discover(suite.config(&[])).unwrap();
    assert_eq!(scan.next().unwrap().unwrap().change, Some(Change::Modified));
    drop(scan);
    let problem = suite.write("test_docs.txt", "");
    let failed: Result<Vec<_>, _> = index.discover(suite.config(&[])).unwrap().collect();
    assert!(failed.is_err());
    assert!(index.removed().is_empty());
    fs::remove_file(problem).unwrap();
    assert_eq!(
        suite.changes(&mut index),
        [("test_a.py".into(), Change::Modified)]
    );
    assert_eq!(index.removed(), &[suite.0.join("test_b.py")]);
}

#[test]
fn new_selection_never_reuses_cached_candidates() {
    let suite = Suite::new(&["test_a.py", "test_b.py", "spec_c.py"]);
    let mut index = FileIndex::default();
    suite.changes(&mut index);
    let mut config = suite.config(&[]);
    config.python_files = vec!["spec_*.py".into()];
    let files = index
        .discover(config)
        .unwrap()
        .collect::<Result<Vec<Candidate>, _>>()
        .unwrap();
    assert_eq!(files.len(), 1);
    assert_eq!(files[0].path, suite.0.join("spec_c.py"));
    assert_eq!(files[0].change, Some(Change::Added));
    assert_eq!(
        index.removed(),
        &[suite.0.join("test_a.py"), suite.0.join("test_b.py")]
    );
}

#[cfg(unix)]
#[test]
fn symlinks_cannot_create_duplicate_visits_or_infinite_recursion() {
    use std::os::unix::fs::symlink;

    let suite = Suite::new(&["tests/test_real.py"]);
    symlink("..", suite.0.join("tests/loop")).unwrap();
    symlink("tests/test_real.py", suite.0.join("test_alias.py")).unwrap();
    symlink("tests", suite.0.join("link")).unwrap();
    symlink("missing", suite.0.join("broken")).unwrap();
    for path in ["test_alias.py", "tests/loop", "link/test_real.py", "broken"] {
        assert!(discover(suite.config(&[path])).is_err(), "{path}");
    }
    let mut config = suite.config(&["tests"]);
    assert!(matches!(
        discover(config.clone()).unwrap().next(),
        Some(Err(DiscoveryError::Unsupported { .. }))
    ));
    config.paths.clear();
    config.ignore = ["broken", "link", "tests/loop"].map(String::from).into();
    assert!(matches!(
        discover(config.clone()).unwrap().next(),
        Some(Err(DiscoveryError::Unsupported { .. }))
    ));
    config.ignore.push("test_alias.py".into());
    assert_eq!(suite.names(config), ["tests/test_real.py"]);
}

#[cfg(unix)]
#[test]
fn reject_queued_path_replaced_by_a_link_to_the_same_file() {
    use std::os::unix::fs::symlink;

    let suite = Suite::new(&["a/test_file.py", "b/test_file.py"]);
    let files = discover(suite.config(&[]))
        .unwrap()
        .collect::<Result<Vec<_>, _>>()
        .unwrap();
    for (old, new) in [("a/test_file.py", "renamed.py"), ("b", "renamed")] {
        let old = suite.0.join(old);
        let new = suite.0.join(new);
        fs::rename(&old, &new).unwrap();
        symlink(&new, &old).unwrap();
    }
    for file in files {
        assert!(matches!(
            file.validate(),
            Err(DiscoveryError::Unsupported { .. })
        ));
    }
}

#[cfg(unix)]
#[test]
fn permission_errors_are_reported_with_the_failing_path() {
    use std::io::ErrorKind;
    use std::os::unix::fs::PermissionsExt;

    let suite = Suite::new(&["sub/test_private.py"]);
    let file = discover(suite.config(&[]))
        .unwrap()
        .next()
        .unwrap()
        .unwrap();
    for path in [&file.path, file.path.parent().unwrap()] {
        let permissions = fs::metadata(path).unwrap().permissions();
        fs::set_permissions(path, fs::Permissions::from_mode(0o000)).unwrap();
        // Root may bypass mode bits (e.g. a containerized CI job).
        let denied = File::open(path).is_err_and(|e| e.kind() == ErrorKind::PermissionDenied);
        // Exercise read_dir itself, without probing a virtualenv marker first.
        let mut config = suite.config(&[]);
        config.collect_in_virtualenv = true;
        let error = discover(config).unwrap().next().unwrap();
        let queued = file.validate();
        fs::set_permissions(path, permissions).unwrap();
        if denied {
            assert!(
                matches!(error, Err(DiscoveryError::Io { path: p, source }) if p == path && source.kind() == ErrorKind::PermissionDenied)
            );
            assert!(queued.is_err());
        }
    }
}

// macOS rejects the filename at creation. The in-memory pattern test
// exercises this path even when the filesystem cannot store it.
#[cfg(all(unix, not(target_os = "macos")))]
#[test]
fn invalid_utf8_is_never_lossily_converted_to_a_worker_argument() {
    use std::ffi::OsStr;
    use std::os::unix::ffi::OsStrExt;

    let suite = Suite::new(&[]);
    fs::write(suite.0.join(OsStr::from_bytes(b"test_\xff.py")), "").unwrap();
    assert!(matches!(
        discover(suite.config(&[])).unwrap().next(),
        Some(Err(DiscoveryError::Unsupported { .. }))
    ));
}

#[test]
#[ignore = "requires python with pytest on PATH"]
fn compare_with_real_pytest_collection() {
    use std::process::Command;

    let suite = Suite::new(&[
        "test_root.py",
        "sub/test_nested.py",
        "sub/other_test.py",
        "sub/ignored.py",
        "sub/skip_test.py",
        "sub/spec_x.py",
        "sub/doc.py",
        "excluded/test_not_run.py",
        "env/test_env.py",
        ".hidden/test_hidden.py",
    ]);
    suite.write("pytest.ini", "[pytest]\n");
    suite.write("env/pyvenv.cfg", "");
    suite.write("other.py", "import pytest\n@pytest.mark.parametrize('x', [1, 2], ids=['red::blue', 'green'])\ndef test_parameter(x): pass\n");

    let collect = |args: &[String]| {
        let output = Command::new("python")
            .current_dir(&suite.0)
            .env("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
            .env_remove("PYTEST_ADDOPTS")
            .env_remove("PYTEST_PLUGINS")
            .args([
                "-m",
                "pytest",
                "--collect-only",
                "-q",
                "-p",
                "no:cacheprovider",
            ])
            .args(args)
            .output()
            .unwrap();
        assert!(
            output.status.success(),
            "{args:?}\n{}\n{}",
            String::from_utf8_lossy(&output.stdout),
            String::from_utf8_lossy(&output.stderr)
        );
        String::from_utf8(output.stdout)
            .unwrap()
            .lines()
            .filter(|s| s.contains("::"))
            .map(str::to_owned)
            .collect::<Vec<_>>()
    };

    let mut custom = suite.config(&[]);
    custom.python_files = vec![
        "sub/spec_?.py".into(),
        "*_test.py".into(),
        "test*.py".into(),
    ];
    custom.norecursedirs = vec!["excluded".into()];
    custom.ignore = vec!["sub/test_nested.py".into()];
    custom.ignore_glob = vec!["*/skip_*.py".into()];
    let custom_args = vec![
        "-o".into(),
        format!("python_files={}", custom.python_files.join(" ")),
        "-o".into(),
        "norecursedirs=excluded".into(),
        "--ignore=sub/test_nested.py".into(),
        "--ignore-glob=*/skip_*.py".into(),
    ];
    let selected = suite.config(&["./other.py::test_parameter[red::blue]"]);
    for (config, args) in [
        (suite.config(&[]), Vec::new()),
        (custom, custom_args),
        (selected.clone(), selected.paths),
    ] {
        let expected = collect(&args);
        let actual: Vec<_> = discover(config)
            .unwrap()
            .flat_map(|task| collect(&task.unwrap().args))
            .collect();
        assert_eq!(actual, expected);
    }
}
