# HTML reports and per-test coverage

For a project with one source directory under the working directory, use
pytest-cov 7.0 or 7.1 with coverage.py 7.10.6 through 7.x. For example,

```sh
burst -n 2 --cov=src/app --cov-branch --cov-context=test \
  --cov-report=term-missing --cov-report=html:reports/coverage tests/
```

Open `reports/coverage/index.html` for the merged report. Use
`--cov-report=html` for the default `htmlcov/` directory. The two options
work independently. HTML does not require test contexts, and contexts are
stored in `.coverage` even without an HTML report. To inspect which tests
hit each line, run `coverage html --show-contexts -d by-test` on that database.

The same options work with `pytest -n 2` or pytest's `addopts`. The
[parallel coverage source and configuration checks](coverage.md) still
apply. These examples use default coverage.py settings.

## How attribution works

Each worker uses pytest-cov's own context hooks with the full pytest node ID,
including parameter IDs. For example, coverage.py can attribute a line to
`tests/test_api.py::test_get[ok]|setup`, `|run` or `|teardown`. The
`no_cover` fixture and marker pause measurement during the call. Setup and
teardown remain measured. Collection uses the empty context, even when a
streaming worker imports its next file after executing tests. Shared fixture
work belongs to the test that triggered setup or teardown on that worker.

Burst checks the active coverage.py tracer before dispatch. Test contexts
require `ctrace` or `pytrace`. With `sysmon` (the default on CPython 3.14
in these coverage.py releases), repeated hits can lose attribution. Burst
explains the fallback and leaves the run to regular pytest, including any
coverage.py warnings. It does the same for missing or changed pytest-cov
context hooks and conflicting coverage.py contexts.

Only the controller generates reports and evaluates `--cov-fail-under`,
after validating all worker databases and merging their lines or arcs.
Ordinary test failures still save data. Use `--no-cov-on-fail` to suppress
reports in that case. Missing or corrupt worker data fails the run without
publishing a partial report or retrying tests.
