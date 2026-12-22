# pytest-burst

**Start running tests before collection finishes.**

Burst runs pytest in parallel on one machine. A Rust scheduler hands out
Python files as it discovers them. While one worker imports a slow module,
another can run a whole file and steal the next one from a busy worker's queue.

**Available from source.** One wheel includes the pytest plugin and the
native `burst` command. [Version 0.1.0](docs/release-notes.md) has yet to
be published to PyPI.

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

If you have a prebuilt wheel, [try Burst without Rust](docs/migration.md)
in a fresh environment. Replace pytest-xdist with the wheel to keep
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

### Worksteal benchmarks

We spread 10,000 lightweight parametrized tests across 100 or 1,000 files
in one directory. Each cell shows **median wall time from launch to exit**
over three fresh runs with two workers and `-n auto --dist=worksteal`.

| Host | Files | pytest-xdist | Burst via pytest | Native `burst` |
| --- | ---: | ---: | ---: | ---: |
| Linux | 100 | 6.51 s | 5.02 s | 4.87 s |
| Linux | 1,000 | 8.73 s | 6.18 s | 6.24 s |
| macOS | 100 | 4.81 s | 3.22 s | 3.82 s |
| macOS | 1,000 | 7.33 s | 4.89 s | 5.17 s |
| Windows | 100 | 9.06 s | 6.77 s | 6.73 s |
| Windows | 1,000 | 13.06 s | 9.34 s | 9.45 s |

Both Burst commands had lower medians than xdist in all six cases. In one
100-file macOS round, the Burst plugin took 5.20 s versus 4.81 s for xdist.
Three rounds on hosted runners give limited evidence for other suites.
See the [raw timings and reproduction steps](benchmarks/studies/collection_767eed9/README.md)
and the separate [results for 20 real projects](#real-project-results).

### Scheduling and selection

In the default `worksteal` mode, workers collect files as they arrive. Burst
uses [past file durations](docs/history.md) to start expensive work early.
Once all files have been assigned, every idle worker can help finish a slow
file. Burst [estimates the savings](crates/burst-runtime/batches.md) from
recent tests and the cost of collecting the file again.
Set `PYTEST_BURST_HISTORY=0` for a cold run or `PYTEST_BURST_TRACE=1` to
see assignments and steals.

Use [placement modes](docs/placement.md) when tests need to share a worker.
Each worker collects the full selection first. Rust verifies that all workers
agree before assigning whole units.

- `--dist=loadfile` keeps each file together.
- `--dist=loadscope` groups methods by class and free functions by module.
- `--dist=loadgroup` keeps matching `xdist_group` marks together across files.

Worksteal switches to `loadfile` for [`--doctest-modules`](docs/doctest.md)
and for [`--pyargs`](docs/placement.md#python-packages-and-modules) with
unambiguous top-level Python modules or regular packages. Explicit placement
modes keep their grouping. Text doctests, custom doctest globs, dotted names
and namespace packages still use serial pytest.

Pytest resolves parameters and applies `-k`, `-m` and `--deselect`. Burst
supports common `python_files`, `norecursedirs`, `--ignore` and `--ignore-glob`
settings.

You can select several tests or distinct parameters in one file, including
when other paths appear between them.

```bash
burst -n 2 'test_cart.py::test_buy[red::1]' test_stock.py 'test_cart.py::test_buy[blue]'
```

For these selections, worksteal uses
[full collection on each worker](docs/placement.md) before assigning whole
files. These files stay whole even when adaptive splitting is enabled.
A missing node stops the run before any test executes. With only one
file, use `--dist=loadscope` or `--dist=loadgroup` to let independent classes
or groups run on different workers.

Burst recognizes the installed pytest11 entry points for **pytest-mock**,
**Faker**, **platformdirs 4.15.1**, **pytest-cov**, [**Hypothesis**](docs/hypothesis.md),
[**pytest-socket**](docs/pytest-socket.md) and
[**pytest-randomly**](docs/randomly.md). It checks the distribution, module
and registered hooks. Explicit `-p pytest_mock`, `-p faker`, `-p platformdirs`,
`-p pytest_cov`, `-p hypothesispytest`, `-p socket` and `-p randomly` also reach
workers with plugin autoload disabled.

On Python 3.11+, the `platformdirs_isolated` fixture redirects platformdirs
lookups to each test's `tmp_path` and restores them at teardown. The usual
[coverage limits](docs/coverage.md) still apply. Bare `--cov` and project
coverage.py settings each trigger serial fallback.

With Hypothesis 6.177.0, Burst switches worksteal to `loadfile` so every
worker sees the same project modules when Hypothesis gathers constants.
Properties keep their generated examples, health checks and failure reports.

For [parallel coverage](docs/coverage.md), use pytest-cov 7.0 or 7.1 with
one source directory below the working directory and default coverage.py
settings. For example, `burst -n 2 --cov=app --cov-branch --cov-fail-under=90`
checks the combined result once. Broader scopes such as `--cov=.`, custom
coverage configuration and unsupported options use serial pytest.

With pytest-randomly, Burst shares the resolved seed across workers and
collects the full selection for shuffling. Use `--randomly-dont-reorganize`
to keep per-test reseeding while streaming files.

For [async tests](docs/async.md), pytest-asyncio 1.5.0 needs function-scoped
test and fixture loop defaults. Set `asyncio_default_fixture_loop_scope = function`
explicitly. AnyIO 4.16.0 must discover only asyncio. AnyIO auto mode with
pytest-asyncio, custom loop factory hooks and module doctests with either
plugin trigger serial fallback.

[pytest-accept 0.3.1](docs/pytest-accept.md) supports ordinary Python tests
on workers. Snapshot updates (`--accept` or `--accept-copy`) and module
doctests with this plugin run serially. Loading pytest-timeout 2.4.0 also
forces serial execution, even with `--timeout=0`.

### When Burst falls back

In these common cases, Burst explains why it is switching to **serial pytest
before assigning any tests**.

- `--collect-only`, `--last-failed`, `--dist=load` and `--dist=each`.
- `-x` or a positive `--maxfail`. Serial pytest can stop within a file without
  other workers starting more tests. `--maxfail=0` disables the limit.
- Unknown plugins and unsupported selection patterns.
- Nested conftests that pytest loads during collection, unless they only
  define [supported fixtures](docs/placement.md#nested-conftests).
- Repeated or overlapping selectors, such as a class and one of its methods,
  a function and one of its parameters, a file and a node in it, overlapping
  directories, or `--keep-duplicates`. Pytest versions differ on these cases.
- Suite-wide hooks outside the [supported selection patterns](docs/placement.md#project-collection-hooks).
  For a simple `pytest_collection_modifyitems` in an already loaded conftest,
  worksteal announces a switch to `loadfile` so each worker sees the full selection.

Use xdist for remote execution or custom schedulers.

The [preflight checks](python/pytest_burst/preflight.py) inspect loaded
plugins and paths. Use serial pytest if tests register plugins during import
or generate parameters based on other files.

### Fixtures and failures

- Session fixtures are local to each worker and can span files. Package
  fixtures can run again for each file, even on the same worker. Use
  `worker_id` (`gw0`, `gw1`, …) and the shared `testrun_uid` to isolate resources.
- A split imports the file on each worker that helps. Shared project fixtures veto
  splitting. Set `PYTEST_BURST_SPLIT=0` to keep files whole if imports have
  side effects or tests depend on module state. The explicit one-file
  shortcut `PYTEST_BURST_SPLIT=1` still works for 64+ independent items.
- Streaming worksteal rechecks files before dispatch. Burst matches reports
  to selected items. Stale files, worker crashes and missing or duplicate
  reports fail the run.
- **Burst never retries dispatched work.** A late collection error stops new
  assignments and lets running files finish. Earlier tests may already have
  changed external state. Forced termination can prevent fixture teardown.

## Contributor roadmap

The [acceptance tests](tests/acceptance/README.md) compare runs with pytest
and xdist. The [local startup benchmark](benchmarks/README.md#local-burst-startup-benchmark)
measures how quickly every worker reaches its first test and compares local
edits against a saved build. The [engine comparison](benchmarks/README.md#comparing-engines-and-suite-growth)
measures time to first setup and total runtime. Burst comparisons require cold runs.

### Real project results

We attempted all [20 pinned pytest-xdist projects](benchmarks/corpus/README.md)
in two local campaigns. The [first campaign](benchmarks/studies/corpus_f925c41/README.md)
at `f925c41` recorded one win, three serial fallbacks and 16 incomplete attempts.

In the [second campaign](benchmarks/studies/corpus_c3c51a4/README.md) at
`c3c51a4`, all 20 projects passed collection. **Burst beat xdist with matching
results on 1 of 20 projects (5%).** Click was faster and attrs was slower.
SQLAlchemy and Datasette ran serially. Of the 16 incomplete attempts, nine
serial references exited nonzero, four timed out and three runs stopped
because of thermal throttling. The laptop also throttled during both parallel
comparisons. Three rounds on this host cannot establish a repeatable speedup.

The second campaign predates the changes to failure limits, module doctests,
`--pyargs`, placement and platformdirs in [the unreleased notes](docs/release-notes.md).

The [partial campaign at `ee17ca8`](benchmarks/studies/corpus_ee17ca8/README.md)
stopped for sustained throttling during Black's first timed serial run.
Click was faster, attrs was slower, and dateutil and Build fell back to
serial pytest for coverage options. Black was incomplete and 15 projects
were unattempted. The score retains all 20 pins, with one observed win (5%).

### Next priorities

The **90% goal requires 18 wins out of 20**. Each win requires parallel
execution with the project's existing pytest command and plugins, the same
selection and outcomes as serial pytest, and a lower median wall time than
xdist. Fallbacks, incompatible projects and incomplete attempts stay in the total.

- [ ] **Real projects.** Resolve the serial reference failures and timeouts.
  Repeat all 20 projects on a host that can sustain the load. Record worker
  activity, fallbacks, time to first call and wall time for the new build.
- [ ] **Compatibility.** Use the recorded fallbacks to prioritize additional
  plugin options and project hooks. Check selection, fixture behavior and
  reporting against serial pytest.
- [ ] **Distribution.** [Rehearse the release](docs/releasing.md) and verify
  the source archive and six platform wheels. Publish to PyPI only after
  approval of the tagged candidate.

### Local execution and compatibility

- [x] Check passing and failing runs with two local workers from a cold start.
- [x] Prove execution overlaps collection and verify each test runs once.
- [x] Trace a steal under uneven load and verify running files keep their owner.
- [x] Reject stale work and missing or duplicate reports.
- [x] Share worker counts, caps and serial mode across both entry points.
- [x] Test plugin selection and reject ambiguous parallel requests.
- [x] Support the documented configurations of [pytest-cov](docs/coverage.md),
  [pytest-randomly](docs/randomly.md), [pytest-socket](docs/pytest-socket.md)
  and [Hypothesis](docs/hypothesis.md).
- [x] Test [platformdirs 4.15.1](tests/acceptance/test_platformdirs.py)
  fixture isolation and restoration on workers.
- [x] Test [project collection hooks](docs/placement.md#project-collection-hooks),
  [`collect_ignore`](docs/placement.md#project-file-exclusions),
  [module doctests](docs/doctest.md) and
  [top-level `--pyargs` targets](docs/placement.md#python-packages-and-modules).
- [x] Give workers separate temporary directories for supported `--basetemp` paths.
- [x] Check worker IDs, run IDs and the corresponding xdist environment variables.
- [x] Test selectors, config files, nested `conftest.py`, generated parameters
  and full collection for cross-file deselection.
- [x] Check fixture lifetimes, output, tracebacks, JUnit XML and exit codes
  across successes, failures, skips, xfails, collection errors and empty runs.
- [x] Preserve [equality assertion details](tests/acceptance/test_behavior.py)
  on pytest 8.4 workers, including full diffs with `-vv`.
- [x] Preserve `--maxfail=0` during worker collection and check serial stopping
  for `-x` and positive limits, including teardown errors.
- [x] Test POSIX Ctrl-C and survivor teardown after worker crashes.
- [x] Build a [wheel](tests/packaging/README.md) and smoke-test both commands.
- [x] Test [switching from pytest-xdist to a prebuilt wheel](docs/migration.md)
  in a clean environment without a Rust toolchain.
- [x] Run Rust and installed-wheel tests in [CI](.github/workflows/ci.yml) on
  Linux, macOS and Windows with Python 3.10/pytest 8.4 and Python 3.14/pytest 9.

### Scheduling and measurement

- [x] Enforce `loadfile`, `loadscope` and `loadgroup` placement during steals.
- [x] Balance [placement reservations](docs/placement.md#execution-and-limits)
  by item count when all units fit in two slots per worker and a different
  pairing lowers the largest assigned count.
- [x] Test opt-in splitting with real workers, including acknowledgements,
  node IDs, fixture lifetimes and crashes in transit.
- [x] Record [cold benchmarks](benchmarks/studies/cold_2610f88/README.md)
  and [existing suite measurements](benchmarks/real_suite/README.md) for
  the initial implementation.
- [x] Choose splits automatically based on estimated savings, collection and
  fixture costs. See the [local measurements](benchmarks/studies/adaptive/README.md).
- [x] [Measure Python and pytest startup and test worker reuse](benchmarks/studies/worker_reuse/README.md)
  across changes to tests, configuration and dependencies. Burst starts
  fresh processes because a preloaded parent can retain stale imports.

### Beyond v1

- [ ] Test recovery after crashes, safe process startup and teardown on cancel.
- [ ] Explore resource limits, exclusive tests, groups, watch mode and profiling.

[MIT license](LICENSE)
