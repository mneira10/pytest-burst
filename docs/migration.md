# Switch from pytest-xdist using a prebuilt wheel

You can keep `pytest -n auto --dist=worksteal` for local runs. Start with
a trusted `pytest_burst-*.whl` for your OS and CPU, Python 3.10+ and uv.
The wheel contains both the pytest plugin and the native `burst` command.
Installing it requires neither Cargo nor Rust.

## Try the wheel in isolation

Use a wheel supplied by your team or from a release candidate. For a
candidate, [verify the hashes and check the platform table](releasing.md#rehearse-and-review)
before choosing **one** wheel in `dist/`. A `.tar.gz` is a source archive
and requires a build. If uv rejects the platform tag, get a compatible wheel.

These Bash commands use a Linux x86-64 example. Substitute your wheel's
absolute path and run from outside the Burst checkout, which disables
pytest plugin autoloading for its own tests.

```bash
wheel=/path/to/dist/pytest_burst-0.1.0-py3-none-manylinux2014_x86_64.manylinux_2_17_x86_64.whl
trial=$(mktemp -d)
uv venv --python 3.14 "$trial/venv"
. "$trial/venv/bin/activate"  # Windows Git Bash uses "$trial/venv/Scripts/activate"
uv pip install --only-binary :all: "$wheel"
uv pip check

mkdir "$trial/example"
cd "$trial/example"
cat > test_cart.py <<'PY'
import os

def test_worker(worker_id):
    assert os.environ.get("PYTEST_BURST_WORKER") == "1"
    assert worker_id in {"gw0", "gw1"}
PY
cp test_cart.py test_refund.py
PYTEST_XDIST_AUTO_NUM_WORKERS=2 pytest -n auto --dist=worksteal
PYTEST_XDIST_AUTO_NUM_WORKERS=2 burst
```

Each command should report two passes. The assertions fail if the tests
run serially. For a [full migration check](../tests/packaging/README.md)
that verifies both workers, command ownership and coexistence, use the
release smoke script with the same wheel.

The wheel requires pytest 8.4 or 9. uv can fetch pytest and its dependencies
unless you set `UV_OFFLINE=1`. For an offline trial, have the interpreter
installed and the dependency wheels cached, or pass
`--no-index --find-links /path/to/wheelhouse` to `uv pip install`.

## Switch a project

1. Keep your existing environment for comparison. Record the selected tests,
   results and exit code from your usual xdist command.
2. In a fresh environment install the same project dependencies and plugins,
   replacing only `pytest-xdist` with the wheel. Update your test dependency
   list and lock file if you use one. Run `uv pip check` and keep the environment
   active so `pytest` finds its matching `burst` on `PATH`.
3. From your project root, run `pytest -n auto --dist=worksteal` with your
   usual selectors. Compare the same tests and outcomes. Use
   `PYTEST_BURST_TRACE=1` to see assignments. A message saying
   `falling back to regular pytest` means the run was serial, even if it
   passed. Check the [compatibility limits](../README.md#when-burst-falls-back)
   before adopting Burst. Use `-n 0` to force serial pytest.

## Keep both installed

If a dependency still needs xdist, a parallel pytest invocation with both
plugins enabled exits with a usage error. In your project, select the
runner per invocation. The example tests above explicitly require Burst.

```bash
pytest -p no:xdist -p no:xdist.looponfail -n auto --dist=worksteal  # Burst
burst                                                             # Burst
pytest -p no:burst -n auto --dist=worksteal                        # xdist
```

Use the original environment or the xdist command for remote workers or
custom schedulers. Keep other project plugins enabled when comparing runs.
