# Installed Burst acceptance tests

Use a clean Python 3.10+ virtual environment with pytest 8.4 or 9. Install the
Burst wheel built for that environment. The only optional dependency is
pytest-xdist for the comparison runs. For example, from the repository root
with a wheel path in `BURST_WHEEL` on POSIX, run

```sh
uv venv --python 3.12 .venv
. .venv/bin/activate
uv pip install 'pytest>=8.4,<10' 'pytest-xdist>=3.6' "$BURST_WHEEL"
python -m pytest tests/acceptance
```

Use `pytest==8.4.*` with Python 3.10 for the lower end of the matrix. To
isolate the outer test process from plugin autoloading, set
`PYTEST_DISABLE_PLUGIN_AUTOLOAD=1` for that command. The harness clears
inherited pytest settings for each child.

The default suite requires both installed entry points. A missing plugin or
executable fails the tests. Only xdist comparisons skip when xdist is absent.
The SIGINT tests skip outside POSIX. To exercise just the real pytest controls
during development, without installing Burst, run

```sh
python -m pytest tests/acceptance -k baseline -rs
```

Each case uses a fresh temporary project. Plugin runs invoke
`pytest -n auto --dist=worksteal` and native runs invoke `burst`, adding
selectors only where needed. `PYTEST_XDIST_AUTO_NUM_WORKERS=2` fixes the
worker count. When xdist is installed, the Burst children block both xdist
entry points through `PYTEST_ADDOPTS`. The baseline children disable autoload
and load only xdist for xdist cases.

The early-start test blocks a module import until another file's test body
observes that import and signals back. A timeout in the real serial and xdist
controls demonstrates the collection barrier. Burst must complete the
handshake. Each test body logs its pytest node ID and worker identity to a
per-process file, independently of reported outcomes. The skew case holds
one worker until the other completes five files and checks
`PYTEST_BURST_TRACE=1` steal diagnostics against the recorded owners.
Use `-s` to see child commands and combined output, or `--basetemp` with a
dedicated disposable directory to inspect the generated projects.
