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

Loading **pytest-timeout 2.4.0** still keeps the run serial. Preflight runs
before collection, so it cannot see every inherited or generated timeout
marker. Even with `--timeout=0`, a marker can start a thread timer that
exits the process without fixture teardown. A signal timer can cover setup
and teardown, and a session deadline stops the entire run between items.
Regular pytest retains control of these timers and the resulting reports.

To run the [snapshot](../tests/acceptance/test_accept.py) and
[timeout](../tests/acceptance/test_timeout.py) checks in a clean environment
with the Burst wheel installed, use

```sh
uv pip install pytest-accept==0.3.1 pytest-timeout==2.4.0 'pytest-xdist>=3.6,<4'
uv run --no-project python -m pytest tests/acceptance/test_accept.py tests/acceptance/test_timeout.py
```
