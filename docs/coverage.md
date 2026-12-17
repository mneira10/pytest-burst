# Parallel pytest-cov

Use pytest-cov 7.0 or 7.1 and coverage.py 7.10.6 through 7.x. From a project
with application code in `app/` and tests in `tests/`, run

```sh
burst -n 2 --cov=app --cov-branch --cov-report=term-missing \
  --cov-report=xml:coverage.xml --cov-fail-under=90 tests/
```

The same coverage options work with `pytest -n 2` and in pytest's `addopts`.
Give `--cov` one existing source directory below the working directory, such
as `app` or `src/mypackage`. Use default coverage.py settings. Burst supports
line or branch measurement, the `cov` fixture, the `no_cover` marker and
fixture, and these reporting options.

- The default terminal report, `term`, `term-missing`, `json` and `xml`, including
  multiple reports and explicit output files.
- `--cov-precision`, `--cov-fail-under` and `--no-cov-on-fail`.

Burst explains the fallback and runs regular pytest before assigning work for
other configurations. Examples include bare `--cov`, `--cov=.`, package names
without a matching directory, multiple sources, symlinked source roots,
`--cov-append`, `--cov-context`, HTML reports, coverage.py configuration files
and `COVERAGE_*` environment settings.

Each worker measures from initial conftest loading through fixture teardown
and saves to a private temporary directory for this run. After the workers
exit, Burst checks every worker database and adds their lines or arcs to the
controller's own measurements. Pytest-cov writes `.coverage`, produces the
requested reports and applies the threshold once. As with serial pytest, a
failing test can still produce coverage. A worker crash or incomplete worker
data fails the run without publishing a partial report or retrying tests.
Burst cleans up the temporary databases on success and failure.
