# Checking an installed wheel

Run these commands from a clean checkout with stable Rust, rustfmt, Clippy
and uv. The root Cargo package supplies the version and a `[[bin]]` target
named `burst`. Commit the workspace `Cargo.lock` at the root. Maturin
(`>=1.10,<2`) builds with `--locked` and includes `python/pytest_burst` in
the same platform wheel as the native executable. No Python extension or
separate Cargo installation of Burst is required.

CI runs the Rust checks once per OS on Linux, macOS and Windows.

```sh
cargo fmt --all -- --check
cargo clippy --workspace --all-targets --locked -- -D warnings
cargo test --workspace --locked
```

Each OS tests Python 3.10 with pytest 8.4 and Python 3.14 with pytest 9.
Start each combination with a fresh `.venv` and empty `dist/`. The commands
below use Bash. For the second combination use `--python 3.14` and
`"pytest==9.*"`. Keep `--no-project` so uv runs the installed wheel without
syncing an editable checkout.

```sh
uv venv --python 3.10
uv build --wheel
uv pip install dist/*.whl "pytest==8.4.*"
uv pip check
uv run --no-project python -m pytest tests --ignore=tests/integration --ignore=tests/acceptance
uv run --no-project python -m pytest tests/integration tests/acceptance

uv pip install "pytest-xdist>=3.6,<4"
uv run --no-project python -m pytest tests/plugin tests/acceptance tests/packaging
```

Pytest discovers `tests/` by default. This checkout disables entry-point
autoloading for the outer pytest process through `addopts`. Run the smoke
checks alone with `uv run --no-project python -m pytest tests/packaging`.
They check the `pytest11` entry point `burst = pytest_burst.plugin` and
verify that the installed distribution owns both the loaded module and the
executable on `PATH`. In a temporary project, two test bodies wait for each
other and record their worker IDs, PIDs and shared run ID. A serial fallback,
wrong engine, duplicate or missing call fails the check. A separate
`burst test_a.py::test_installed` run must leave the other file untouched.

To check a [prebuilt wheel](../../docs/migration.md) without a Rust toolchain,
set `BURST_WHEEL` to its path and run the same script as the release jobs.
Use `UV_OFFLINE=1` with a cached interpreter and dependency wheels.

```sh
UV_OFFLINE=1 bash tools/smoke_release.sh "$BURST_WHEEL" 3.14 '9.*'
```

The script creates disposable xdist-only and Burst-only environments, then
adds xdist to the latter. It sets `BURST_SMOKE_PLUGINS` for each stage so a
missing or unexpected plugin fails the run. The child commands use ordinary
plugin discovery, including the usage error for an ambiguous parallel run
and both explicit choices. Passing an sdist instead exercises the separate
source build, which requires Rust.
