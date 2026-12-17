# Using pytest-socket with Burst

Burst supports the installed `socket` entry point from **pytest-socket 0.7.0,
0.8.0 and 0.8.1**. In an environment with Burst and pytest-socket installed,
run either command to block socket creation during tests.

```sh
burst -n 2 --disable-socket
pytest -p no:xdist -n 2 --disable-socket
```

With plugin autoload disabled, load both entry points explicitly.

```sh
pytest --disable-plugin-autoload -p burst -p socket -n 2 --disable-socket
```

You can also put options in `pytest.ini`. For example, this allows Unix
domain sockets while keeping Internet sockets disabled.

```ini
[pytest]
addopts = --disable-socket --allow-unix-socket
```

Burst passes the effective `--disable-socket`, `--allow-unix-socket`,
`--allow-hosts` and `--force-enable-socket` options to each worker. The
installed plugin applies its own markers, fixtures and per-test cleanup.
For example, `--allow-hosts=127.0.0.1` permits socket creation and restricts
`connect()` by host. Hostnames can trigger DNS lookups on each worker.
Use literal IP addresses for offline tests. The plugin's test setup hooks
do not protect module imports during collection.

Burst falls back to serial pytest for unreviewed versions, changed hooks,
local shadows and plugins that would depend on a conftest to load with
autoload disabled. Use `-p socket` to select the installed entry point.
Loading the module directly with `-p pytest_socket` bypasses entry point
identification.

To run the [offline acceptance tests](../tests/acceptance/test_socket.py)
with an installed Burst wheel in a clean virtual environment, run

```sh
uv pip install pytest-socket==0.8.1
uv run --no-project python -m pytest -q tests/acceptance/test_socket.py
```
