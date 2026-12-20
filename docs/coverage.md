# Parallel pytest-cov

Use pytest-cov 7.0 or 7.1 and coverage.py 7.10.6 through 7.x. From a project
with application code in `app/` and tests in `tests/`, run

```sh
burst -n 2 --cov=app --cov-branch --cov-report=term-missing \
  --cov-report=xml:coverage.xml --cov-fail-under=90 tests/
```

The same coverage options work with `pytest -n 2` and in pytest's `addopts`.
Give `--cov` one existing source directory below the working directory, such
as `app` or `src/mypackage`. Burst supports line or branch measurement, the
`cov` fixture, the `no_cover` marker and fixture, and these reporting options.

- The default terminal report, `term`, `term-missing`, `json`, `xml` and `html`,
  including multiple reports and explicit destinations.
- `--cov-precision`, `--cov-fail-under` and `--no-cov-on-fail`.
- [Per-test contexts and HTML reports](coverage-context.md). Use
  `--cov-context=test` with the installed pytest-cov context hooks and
  coverage.py's `ctrace` or `pytrace` core. With `sysmon`, Burst leaves test
  contexts to regular pytest. HTML reports work independently of contexts.

## Project configuration

Coverage.py can discover a local project file such as `.coveragerc`,
`setup.cfg`, `tox.ini` or `pyproject.toml`. You can also select a file under
the working directory with `--cov-config`. With the following `tox.ini`, run
`burst -n 2 tests docs --cov-config=tox.ini --cov=dateutil`.

```ini
[coverage:run]
source = dateutil

[coverage:report]
skip_covered = True
show_missing = True
```

For a project with `src/dateutil/__init__.py`, the name `dateutil` can refer
to the package installed in the test environment or imported directly from
`src/`. Burst checks that the controller and workers can resolve one regular
top-level package unambiguously. Coverage.py keeps the package name for
measurement, including when the installed files live outside the checkout.

Use bare `--cov` to take the source from the project file. For example,
`burst -n 2 tests --cov --cov-report=term-missing` can measure two separate
directories with this `pyproject.toml`.

```toml
[tool.coverage.run]
source = ["src/app", "src/helpers"]
branch = true
omit = ["*/generated.py"]

[tool.coverage.report]
exclude_also = ["if TYPE_CHECKING:"]
fail_under = 90
precision = 2
```

Each directory must exist below the working directory. Sources must be
literal, disjoint directories or a single package as described above.
Explicit `--cov=SOURCE` and `--cov-branch` take precedence as in pytest-cov.
Run-time omissions affect the saved data. Report filters, exclusions,
precision, XML and JSON output settings and thresholds apply on the controller.
For an HTML report with per-line attribution, set `directory` and
`show_contexts = true` in `[tool.coverage.html]` and run with both
`--cov-context=test` and `--cov-report=html`.

Burst explains the fallback and runs regular pytest before assigning work
for unsupported settings. These include unbounded `--cov`, `--cov=.`,
repeated `--cov`, ambiguous imports, symlinked roots or config files, config
files with `$VAR` or `${VAR}` substitutions, custom data files, parallel or
relative file settings, path aliases, plugins, patches, explicit tracer
settings, coverage.py's own `context` and `dynamic_context` settings,
`--cov-append`, LCOV reports and `COVERAGE_*` environment settings.

## Combining results

Each worker measures from initial conftest loading through fixture teardown
and saves to a private temporary directory for this run. After the workers
exit, Burst checks every worker database and adds their lines or arcs to the
controller's own measurements. Pytest-cov writes `.coverage`, produces the
requested reports and applies the threshold once. As with serial pytest, a
failing test can still produce coverage. A worker crash, configuration drift
or incomplete worker data fails the run without publishing a partial report
or retrying tests. Burst cleans up the temporary databases on success and
failure.
