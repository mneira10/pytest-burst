# Using pytest-accept with Burst

Burst can run ordinary Python tests in parallel with **pytest-accept
0.3.1** installed. With plugin autoload disabled, request the installed
entry point explicitly.

```sh
pytest --disable-plugin-autoload -p burst -p accept -n 2
```

Each worker runs the real plugin. It keeps failed comparisons in the
worker's pytest session and leaves assertions and existing snapshots
unchanged. Its file hook returns no collectors and only hashes files
during updates. Pytest's usual file selection still applies.

Burst falls back to regular pytest in these cases.

* `--accept` and `--accept-copy` patch assertion rewriting and collect edits
  for a single writer at session finish. Regular pytest applies the edits
  to the source or its `.new` copy, including when enabled through `addopts`.
* Even without either flag, the plugin enables doctest continuation and
  tracks failed examples. With this plugin, `--doctest-modules` stays
  serial. The usual [text doctest restrictions](doctest.md) also apply.
* Other plugin versions, changed hooks, module aliases, local shadows and
  conftest-only loading with autoload disabled fail the startup checks.

## When pytest-timeout is also installed

Loading **pytest-timeout 2.4.0** keeps the run serial, with or without
pytest-accept. Burst checks the installed `timeout` entry point and reports
the first applicable reason using the plugin's resolved settings.

* A session deadline applies to the whole run. The plugin checks it between
  tests. Both `--session-timeout=0` and `session_timeout = 0` set an immediate
  deadline, so pytest can finish the first test and stop before the second.
* A positive per-test default can come from `--timeout`, `PYTEST_TIMEOUT` or
  `timeout` in the pytest configuration. Timers can include setup and teardown.
  A signal timeout during the test can fail it and let pytest run teardown.
  A thread timer can exit the process before teardown or reporting. A marker
  can change the method as well as the duration.
* Even with no per-test default or with `--timeout=0`, an inherited marker
  can arm a thread timer. A fixture can add a function-only timeout during
  setup, after even a full collection has finished.

Keep the plugin enabled to preserve these behaviors. If the suite does
not use its settings, markers or hooks, `-p no:timeout` disables the plugin
for that invocation. A module alias, a shadowed module or a different
release still gets the generic unknown-plugin fallback.

To run the [snapshot](../tests/acceptance/test_accept.py) and
[timeout](../tests/acceptance/test_timeout.py) checks in a clean environment
with the Burst wheel installed, use

```sh
uv pip install pytest-accept==0.3.1 pytest-timeout==2.4.0 'pytest-xdist>=3.6,<4'
uv run --no-project python -m pytest tests/acceptance/test_accept.py tests/acceptance/test_timeout.py
```
