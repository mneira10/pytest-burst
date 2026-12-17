# Worksteal with 10,000 tests

[Linux x86-64](linux.jsonl) · [macOS arm64](macos.jsonl) ·
[Windows x86-64](windows.jsonl) · [GitHub Actions run](https://github.com/mneira10/pytest-burst/actions/runs/49982624853)

The [benchmark commit](https://github.com/mneira10/pytest-burst/commit/da7fd90a1419b5a4df761b5c0acd0eff8d7a84f9)
used the optimized runtime from `767eed9`. Each OS ran all three commands
on one hosted runner with the same release wheel, Python 3.12.14, pytest
9.2.0 and pytest-xdist 3.9.0. Compare commands within each row of the
[results table](../../../README.md#worksteal-benchmarks). Hardware and load
differed across runners.

The [driver](compare.py) generated 100 files of 100 cases each, then 1,000
files of 10 cases each. Every case checks an integer round trip. Each launch
got a fresh project, home and pytest cache. OS caches could be warm. Each
command ran first, second and last once across three rounds per file count.

The [harness](../../real_suite/README.md) disabled plugin autoload, selected
xdist or Burst explicitly for `pytest`, and used the native launcher for
`burst`. All three used `-n auto --dist=worksteal` with
`PYTEST_XDIST_AUTO_NUM_WORKERS=2`. Both workers ran tests in all 54 samples.
The harness checked selected IDs, exactly one call per test, setup, call
and teardown outcomes, forwarded reports and exit status against serial
pytest. It discarded the per-test traces after validation.

Each JSONL file begins with environment and wheel metadata. `burst-pytest`
identifies the plugin and `burst` the native command. Round zero is the
excluded serial reference for each size. The table uses the median
`exit_ns` for rounds 1–3, converted to seconds. This includes startup,
collection, execution, reporting, probe overhead and shutdown. Generation
and trace checks run outside the timer. Three samples give little precision.
On Windows at 100 files, the single serial reference (6.59 s) finished
sooner than either Burst median.

## Reproduce

Run `python benchmarks/studies/collection_767eed9/report.py` to check the
saved rows and print the table. To repeat the measurements, use Bash in a
clean checkout with stable Rust and uv. Choose a new output file each time.

```bash
uv venv --python 3.12.14
uv build --wheel
uv pip install -r benchmarks/requirements.txt dist/*.whl
uv pip check
export BENCHMARK_COMMIT="$(git rev-parse HEAD)"
uv run --no-project python benchmarks/studies/collection_767eed9/compare.py dist/*.whl measurements.jsonl
```
