# pytest-burst

**Start running tests before collection finishes.**

Burst runs pytest in parallel on one machine. A Rust scheduler hands out
Python files as it discovers them. While one worker imports a slow module,
another can run a whole file and steal the next one from a busy worker's queue.

**Available from source.** One wheel includes the pytest plugin and the
native `burst` command. A tagged v1 release is still pending.

## Install from source

You'll need uv and stable Rust with Cargo. Burst requires Python 3.10+ and
pytest 8.4 or 9. Run these Bash commands in a clean checkout to build the
wheel and install it in a fresh environment.

```bash
uv venv --python 3.14
. .venv/bin/activate
uv build --wheel
uv pip install dist/*.whl
uv pip check
```

Keep the environment active so pytest can find `burst` on `PATH`. This
checkout disables plugin autoloading for its own tests, so try both commands
in a temporary project. Each should report two passes.

```bash
cd "$(mktemp -d)"
echo 'def test_checkout(): pass' > test_cart.py
echo 'def test_refund(): pass' > test_refund.py
pytest -n auto --dist=worksteal
burst
```

## Migrate from pytest-xdist

Replace pytest-xdist with the wheel in your test environment to keep
`pytest -n auto --dist=worksteal` unchanged. The `burst` command disables
xdist and sets `-n auto --dist=worksteal` by default.

```bash
burst test_cart.py::test_checkout  # Select one node ID
burst -n 2                         # Use two workers
pytest -n auto --maxprocesses=4    # Cap the automatic count
pytest -n 0                        # Run serially
burst -n 0                         # Run serially
```

Plain `pytest` stays serial by default. Use `-n 0` to force serial execution.
With a positive count or `auto`, Burst treats `--dist=no` as `worksteal`.

**Keeping both plugins?** Parallel `pytest` runs raise a usage error if both
plugins are enabled. Select one explicitly.

```bash
pytest -p no:xdist -p no:xdist.looponfail -n auto --dist=worksteal  # Burst
pytest -p no:burst -n auto --dist=worksteal                        # xdist
```

### When Burst falls back

Workers use pytest to collect each file, apply `-k` and `-m` filters and
resolve per-test parameters. Set `PYTEST_BURST_TRACE=1` to see assignments
and steals. In these common cases, Burst prints a reason and switches to
**serial pytest before assigning any tests**.

- `--collect-only`, `-x`/`--maxfail`, `--last-failed` and `--ignore`.
- Unknown plugins, suite-wide hooks like `pytest_collection_modifyitems`,
  or a `conftest.py` that pytest hasn't loaded yet.
- Custom `python_files` or `norecursedirs`, overlapping paths or multiple node
  IDs from the same file.
- Distribution modes `load`, `loadfile`, `loadscope`, `loadgroup` and `each`.
  Only `worksteal` runs in parallel. Use xdist for `xdist_group` placement,
  remote workers or custom schedulers.

The [preflight checks](python/pytest_burst/preflight.py) inspect loaded
plugins and paths. Use serial pytest if tests register plugins during import
or generate parameters based on other files.

### Fixtures and failures

- Session fixtures are local to each worker and can span files. Package
  fixtures can run again for each file, even on the same worker. Use
  `worker_id` (`gw0`, `gw1`, …) and the shared `testrun_uid` to isolate resources.
- Only queued files can move. A single large file stays on one worker.
  Burst rechecks files before dispatch and matches reports to selected
  items. Stale files, worker crashes and missing or duplicate reports fail
  the run.
- **Burst never retries dispatched work.** A late collection error stops new
  assignments and lets running files finish. Earlier tests may already have
  changed external state. Forced termination can prevent fixture teardown.

## Contributor roadmap

The [acceptance tests](tests/acceptance/README.md) compare runs with pytest
and xdist. The [benchmark harness](benchmarks/README.md) measures time to
first setup and total runtime. Burst comparisons currently require cold runs.

### Local execution and compatibility

- [x] Check passing and failing runs with two local workers from a cold start.
- [x] Prove execution overlaps collection and verify each test runs once.
- [x] Trace a steal under uneven load and verify running files keep their owner.
- [x] Reject stale work and missing or duplicate reports.
- [x] Share worker counts, caps and serial mode across both entry points.
- [x] Test plugin selection and reject ambiguous parallel requests.
- [x] Check worker IDs, run IDs and the corresponding xdist environment variables.
- [x] Test selectors, config files, nested `conftest.py`, generated parameters
  and full collection for cross-file deselection.
- [x] Check fixture lifetimes, output, tracebacks, JUnit XML and exit codes
  across successes, failures, skips, xfails, collection errors and empty runs.
- [x] Test serial `-x`, POSIX Ctrl-C and survivor teardown after worker crashes.
- [x] Build a [wheel](tests/packaging/README.md) and smoke-test both commands.
- [x] Run Rust and installed-wheel tests in [CI](.github/workflows/ci.yml) on
  Linux, macOS and Windows with Python 3.10/pytest 8.4 and Python 3.14/pytest 9.

### Remaining work

- [ ] Enforce `loadfile`, `loadscope` and `loadgroup` placement during steals.
- [ ] Split large files when the savings justify extra collection and fixture
  setup. Compare fixture counts and elapsed time against unsplit runs.
- [ ] Connect the [batch transfer model](crates/burst-scheduler/src/transfer.rs)
  to real workers and test acknowledgements, node IDs and crashes in transit.
- [ ] Publish validated benchmark data and a tagged release.

### Beyond v1

- [ ] Evaluate persistent workers with isolation and invalidation between runs.
- [ ] Test recovery after crashes, safe process startup and teardown on cancel.
- [ ] Explore resource limits, exclusive tests, groups, watch mode and profiling.

[MIT license](LICENSE)
