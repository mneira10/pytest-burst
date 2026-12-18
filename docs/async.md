# Async tests

Burst recognizes the installed `asyncio` entry point from pytest-asyncio
1.5.0 and `anyio` from AnyIO 4.16.0. Each pytest worker runs the plugins'
own collection, fixture and coroutine hooks.

For unmarked asyncio tests and async `@pytest.fixture` functions, use these
settings in `pytest.ini` with either launcher.

```ini
[pytest]
asyncio_mode = auto
asyncio_default_fixture_loop_scope = function
```

The default test loop scope is already `function`. Leave AnyIO in strict
mode when pytest-asyncio is loaded. To use `@pytest.mark.anyio` with both
plugins installed, set `asyncio_mode = strict` and let AnyIO handle the
marked tests. AnyIO auto mode is also supported when running AnyIO alone.

Burst forwards `--asyncio-mode`, `--asyncio-debug` and `--anyio-mode`,
including values from `addopts`. With plugin autoload disabled, load the
entry points at startup. For example, with the settings above, run

```sh
pytest --disable-plugin-autoload -p burst -p asyncio -p anyio -n 2
burst --disable-plugin-autoload -p asyncio -p anyio -n 2
```

## Limits

- Both pytest-asyncio loop defaults must be `function`. An unset fixture
  loop scope can follow a wider fixture scope and triggers serial fallback.
  Preflight does not import tests to inspect individual `loop_scope`
  overrides. Use `-n 0` if separate modules need to share one event loop.
- AnyIO must discover only the asyncio backend. Burst uses serial pytest
  for other backend lists, AnyIO auto mode alongside pytest-asyncio,
  `--doctest-modules` with either plugin, and custom loop factory hooks
  in a project conftest.
- Both plugins register shared fixtures, so the normal checks prevent
  splitting a streaming file. Session fixtures remain local to a worker.
  Workers verify plugin identity, hook implementations, registration order
  and settings before collection. A mismatch aborts the run.

## Datasette

The [pinned Datasette configuration](https://github.com/simonw/datasette/blob/1b5acfa5a98d67649432aedd8207d874181484af/pytest.ini)
uses the asyncio defaults above. **Datasette 1.0a49 still falls back.**
Its [pytest plugin](https://github.com/simonw/datasette/blob/1b5acfa5a98d67649432aedd8207d874181484af/datasette/_pytest_plugin.py)
tracks instances through the whole test protocol and exempts instances
created during wider fixture setup. A separate audit must verify closure
after failed calls, reuse by wider fixtures and warnings during cleanup.
The [project conftest](https://github.com/simonw/datasette/blob/1b5acfa5a98d67649432aedd8207d874181484af/tests/conftest.py#L78-L143)
also sets a session loop for `ds_client`, registers `--playwright`, changes
process state and reorders tests. Those hooks need independent checks for
worker startup, selection and teardown. The async comparisons here use
synthetic projects.
