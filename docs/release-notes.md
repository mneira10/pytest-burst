# pytest-burst 0.1.0 (unreleased)

These notes cover the [source version](../Cargo.toml) on `main` at
`8f8c7bd`. Burst runs tests on one machine with Python 3.10+ and
pytest 8.4 or 9.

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

## Compatibility changes on main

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

### Project configuration

- A single [supported hook](placement.md#project-collection-hooks) for
  `pytest_collection_modifyitems` in an already loaded `conftest.py`
  also switches `worksteal` to `loadfile`.
  Each worker collects the entire selection. Workers must agree on the
  ordered tests before execution. Files can finish in different orders.
- `--basetemp` gives each worker a separate subdirectory. Use a disposable
  directory outside the project and collection paths. Pytest clears its
  contents. Overlapping or ambiguous paths can trigger serial fallback.

The switch to `loadfile` still allows parallel execution. A message saying
`falling back to regular pytest` means the run is serial. Common
[fallbacks](../README.md#when-burst-falls-back) include unknown plugins,
`-x`, `--dist=load` and `--dist=each`.

## Pending work

On pytest 8.4, worker failures can omit equality comparison details.
Rerun the failing test with `pytest -n 0` to see the serial report.
The reporting fix is still in progress.

The [release candidate](releasing.md) still needs to be built and
verified before maintainers can approve publication to PyPI.
