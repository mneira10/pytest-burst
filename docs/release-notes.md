# pytest-burst 0.1.0 (unreleased)

This [unreleased version](../Cargo.toml) runs tests on one machine with
Python 3.10+ and pytest 8.4 or 9.

## Switching from pytest-xdist

In a fresh environment, keep your project dependencies and replace
pytest-xdist with a [wheel built from source](../README.md#install-from-source)
or a [trusted wheel for your platform](migration.md). Run your usual
`pytest -n auto --dist=worksteal` or use `burst`. Compare selected tests,
outcomes and exit codes. Set `PYTEST_BURST_TRACE=1` to see assignments.

If both plugins are installed, `burst` disables xdist automatically.
Use `pytest -p no:burst -n auto --dist=worksteal` to run xdist. A parallel
`pytest` command with both enabled raises a usage error. Keep xdist for
remote workers or custom schedulers.

## Compatibility changes

### Optional plugins

Burst checks the installed pytest entry points for these plugins.

- With [pytest-cov](coverage.md) 7.0 or 7.1, Burst combines worker coverage
  before pytest-cov applies the threshold. Use coverage.py `>=7.10.6,<8`
  with default settings and one source directory below the working
  directory, such as `--cov=app`.
  Bare `--cov`, `--cov=.` and custom coverage configuration run serially.
- [pytest-socket](pytest-socket.md) 0.7.0, 0.8.0 and 0.8.1 apply socket
  options, markers and fixtures on each worker. `--disable-socket` does
  not block sockets opened during collection.
- [pytest-randomly](randomly.md) 3.16.0, 4.0.0, 4.0.1, 4.1.0, 5.0.0 and
  5.1.0 share one seed across workers. Shuffling switches `worksteal` to
  full collection with `loadfile`. Use `--randomly-dont-reorganize` to
  keep per-test reseeding without shuffling. Custom seeders and
  `--randomly-dont-reset-seed` require serial pytest.
- [Hypothesis](hypothesis.md) 6.177.0 on Python 3.11+ uses full collection.
  Workers keep each property and its examples together. Burst recognizes
  a single startup `pytest_configure` hook that registers and loads a
  [supported literal profile](hypothesis.md#profiles-in-pytest_configure).
  Other Hypothesis versions and dynamic profile hooks run serially.
- On Python 3.11+, the installed **platformdirs 4.15.1** plugin provides
  `platformdirs_isolated` on workers. The fixture redirects lookups to the
  test's `tmp_path` and restores them at teardown, even after a failure.
  With autoload disabled, use `-p platformdirs`. Other plugin versions and
  local modules that shadow the plugin trigger serial fallback.
- [pytest-asyncio 1.5.0 and AnyIO 4.16.0](async.md) run their own hooks
  on workers. Both pytest-asyncio loop defaults must be `function`. An
  unset fixture loop scope triggers serial fallback. AnyIO must discover
  only asyncio and can use auto mode only without pytest-asyncio. Custom
  loop factory hooks and module doctests with either plugin run serially.
- [pytest-accept 0.3.1](pytest-accept.md) runs ordinary Python tests on
  workers. With this plugin, `--accept`, `--accept-copy` and
  `--doctest-modules` use serial pytest. Loading pytest-timeout 2.4.0
  keeps execution serial even with `--timeout=0`.

### Selection and placement

Both options below switch `worksteal` to `loadfile`. Each worker collects
the full selection before execution. Explicit placement modes keep their
grouping.

- [`--doctest-modules`](doctest.md) finds examples even in Python modules
  outside `python_files`. Each worker imports the modules and collects
  ordinary tests in matching files. Custom `--doctest-glob` patterns,
  discovered `test*.txt` files and explicit text targets run serially.
- [`--pyargs`](placement.md#python-packages-and-modules) accepts unambiguous
  top-level Python modules and regular packages, including names from
  `testpaths`. Dotted names, namespace packages and selections that mix
  names and paths run serially. If workers resolve different targets or
  load different startup conftests, Burst stops before execution.

Workers running larger [placement units](placement.md#execution-and-limits)
reserve their next unit just before the last test. Faster workers can take
unclaimed work until then. When all units fit in two slots per worker, Burst
prefers pairing larger reservations with smaller active units if that
reduces the largest item count assigned to any worker.

### Project configuration

- A single [supported hook](placement.md#project-collection-hooks) for
  `pytest_collection_modifyitems` in an already loaded `conftest.py`
  also switches `worksteal` to `loadfile`.
  Each worker collects the entire selection. Workers must agree on the
  ordered tests before execution. Files can finish in different orders.
- Literal relative paths in a startup `collect_ignore` list and supported
  Python version guards use [full collection](placement.md). Explicit
  targets still take precedence. Computed paths and `collect_ignore_glob`
  keep the run serial.
- [Nested conftests](placement.md#nested-conftests) that only define plain
  fixtures no longer force a serial run. Hooks and other top-level code do.
- `--basetemp` gives each worker a separate subdirectory. Use a disposable
  directory outside the project and collection paths. Pytest clears its
  contents. Overlapping or ambiguous paths can trigger serial fallback.

The switch to `loadfile` still allows parallel execution. A message saying
`falling back to regular pytest` means the run is serial. Common
[fallbacks](../README.md#when-burst-falls-back) include unknown plugins,
`--dist=load` and `--dist=each`.

### Failure limits and reports

An effective `-x` or positive `--maxfail` still runs serially so pytest can
stop at the exact limit. A failed call and a teardown error in one test can
exhaust `--maxfail=2`. Workers now preserve an explicit `--maxfail=0` that
overrides a configured limit. This keeps generated parameter IDs consistent
with serial pytest when collection hooks distinguish zero from an omitted limit.

Workers preserve equality assertion details on pytest 8.4 and 9, including
custom comparisons. Use `-vv` for full diffs. On pytest 9, Burst reports
built-in subtest results separately from the parent call. A failed subtest
fails the run even when the parent passes.

## Benchmark and release status

The [first campaign](../benchmarks/studies/corpus_f925c41/README.md) at
`f925c41` recorded one win, three serial fallbacks and 16 incomplete attempts.
In the [second campaign](../benchmarks/studies/corpus_c3c51a4/README.md) at
`c3c51a4`, **1 of 20 projects (5%)** ran in parallel with matching outcomes
and a lower median wall time than xdist. The 90% goal requires 18 wins.
Click was faster, attrs was slower, and SQLAlchemy and Datasette fell back
to serial pytest. All 20 passed collection, but 16 attempts were incomplete.
Nine serial references exited nonzero, four timed out and three attempts
stopped during the first Burst run because of thermal throttling.

The laptop also throttled during the second campaign's Click and attrs
comparisons. That campaign predates the failure-limit, doctest, `--pyargs`,
placement and platformdirs changes in PRs #37–41.

The [partial campaign at `ee17ca8`](../benchmarks/studies/corpus_ee17ca8/README.md)
added 60-second rests between pytest invocations. Click was faster and
attrs was slower. Dateutil and Build passed their serial references and
fell back to serial pytest for coverage options. Sustained throttling
stopped Black during its first timed serial run, leaving one incomplete
attempt and 15 unattempted projects. The partial score is one win out
of 20 (5%).

**0.1.0 remains unpublished.** Maintainers still need to
[rehearse the release](releasing.md), verify the source distribution and
six native wheels, and review the tagged candidate before approving a PyPI upload.
