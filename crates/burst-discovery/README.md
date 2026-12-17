# burst-discovery

This Rust 2021 crate streams regular Python test files to the coordinator. It
has no dependencies. Pytest still decides which items exist and which run.

## Cold scan

```rust
use burst_discovery::{discover, Config, DiscoveryError};

fn scan(cwd: &std::path::Path, paths: Vec<String>) -> Result<(), DiscoveryError> {
    let mut config = Config::new(cwd);
    config.paths = paths;
    let scan = discover(config)?;
    // A worker that accepts only one argument must defer to pytest
    // before starting the run if scan.has_grouped_selectors() is true.
    for result in scan {
        let candidate = result?;
        // Queue the entire Candidate. Immediately before dispatch:
        candidate.validate()?;
        // Give pytest candidate.args unchanged in the same cwd.
    }
    Ok(())
}
```

`Config::new(cwd)` supplies pytest 8.4 and 9 defaults. Set the resolved
`paths`, `python_files`, `norecursedirs`, `ignore` and `ignore_glob` fields as
`Vec<String>` and `collect_in_virtualenv` as a boolean. Empty paths select the
working directory. Resolve testpaths and configuration in the controller first.

`discover(config)` checks explicit targets and patterns before returning a
`Discovery` iterator. Each step yields a `Result<Candidate, DiscoveryError>`.
The walk sorts each directory separately and visits directories depth first.
A single file argument doesn't trigger a directory scan.

- `Candidate.path` is an absolute `PathBuf`. `Candidate.args` contains one
  absolute filename for a walked file or the original explicit arguments.
  Files named explicitly bypass patterns and ignores. Selector text stays
  intact, including parameter IDs containing `::`.
- Distinct selectors for one file share a task in argument order. The first
  occurrence determines file order. Repeated directory arguments collapse
  to one visit. Other overlapping roots, repeated files and repeated identical
  selectors require pytest because duplicate selection varies across versions.
- Filename and directory patterns support literal text, `*` and `?`. Patterns
  containing a separator match paths, with wildcards allowed across separators.
  Ignore globs match absolute paths after resolving them against the cwd.
  Walks skip `__pycache__` and respect virtualenv and Conda markers.

## Correctness and fallback

Before streaming, the controller must check for custom collection hooks,
conftest exclusions, plugins needing all items, `--pyargs`, `--keep-duplicates`,
doctest options and other collection modes beyond ordinary Python files.
This crate does not inspect Python code or the plugin registry.

Defer to full pytest on setup errors, including ambiguous arguments, character
class patterns, unsupported file types and inaccessible targets. A walk can
also hit an unreadable directory, non-UTF-8 path, ambiguous filename, potential
`test*.txt` doctest or a symlink to a selected file or directory. The first
error ends iteration. Fall back only while no work has started. If work has
started, stop and report the error without replaying tests.

Always call `Candidate::validate()` just before dispatch, including stolen work.
Reject the task on **any** error. Validation reopens the file and compares
metadata and a process-local 64-bit content fingerprint. It catches ordinary
edits including same-size rewrites with restored timestamps. The fingerprint
is non-cryptographic. This check cannot prevent a write after validation or
detect changes to imported dependencies.

## Optional in-memory index

Create `let mut index = FileIndex::default()` and reuse `index.discover(config)`
across scans to populate `Candidate.change` with `Some(Change::Added)`,
`Some(Change::Modified)` or `Some(Change::Unchanged)`. Cold scans return
`None` for this field. Each scan lists directories again and fingerprints
all selected files. A previous entry never queues or suppresses work.

After successful exhaustion, `index.removed()` lists paths no longer selected,
including files excluded by changed settings. Dropping an iterator early or
encountering an error leaves the previous completed index intact.

## Tests

Run `cargo test` in this directory. To compare full pytest collection against
the combined node IDs collected from individual candidates, also run the
optional test with each supported pytest version.

```sh
uv run --isolated --no-project --with 'pytest==8.4.*' cargo test --test discovery -- --ignored
uv run --isolated --no-project --with 'pytest==9.*' cargo test --test discovery -- --ignored
```
