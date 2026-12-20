# Datasette 1.0a49 and serial fallback

Keep the `datasette` pytest plugin enabled. Burst falls back before dispatch
when it encounters this plugin. To request serial execution explicitly with
the [pinned selection](../benchmarks/corpus/projects.toml), run either command.

```sh
pytest -n 0 -m 'not serial'
burst -n 0 -m 'not serial'
```

When this is the first blocker, the fallback message names
`datasette (datasette._pytest_plugin)` and says it wraps
`pytest_runtest_protocol` and `pytest_fixture_setup`. Burst checks the
wrappers registered by the same unrecognized plugin. The message makes no
assumption about its version or whether tracking is enabled.

The [recorded study](../benchmarks/studies/corpus_c3c51a4/) selected 5,529
tests and recorded 5,167 calls on the controller in each Burst round.
It established no parallel result for Datasette.

## What the wrappers do

The [pinned plugin](https://github.com/simonw/datasette/blob/1b5acfa5a98d67649432aedd8207d874181484af/datasette/_pytest_plugin.py)
wraps the constructor at configuration time when `datasette_autoclose` is
enabled, the default. Each test protocol tracks weak references in a
context variable from setup through teardown. The fixture wrapper removes
references added during class, module, package and session fixture setup.
Those fixtures own their cleanup and can reuse an instance across tests.

After teardown, even on failure, the protocol wrapper restores the previous
context and closes surviving tracked instances in reverse order. A close
exception becomes a `PytestUnraisableExceptionWarning` on the item. A warning
filter can raise it after pytest has already reported teardown. Turning off
autoclose changes the suite's cleanup behavior and leaves both hooks registered.

## What still needs verification

* Burst workers run the test protocol, but the controller replays reports
  without forwarding `pytest_warning_recorded`. A teardown report alone
  cannot establish that later cleanup succeeded or reproduce its warnings.
  Support needs a verified installed distribution, matching configuration
  and wrapper order, and checks for cleanup errors after reports.
* Wider fixtures are local to each worker. Streaming workers can keep
  session fixtures until shutdown. The [project conftest](https://github.com/simonw/datasette/blob/1b5acfa5a98d67649432aedd8207d874181484af/tests/conftest.py#L82-L157)
  gives `ds_client` a session loop and closes it manually, despite the
  [function loop default](async.md). It also changes process state, adds
  a report header and `--playwright`, marks skips and moves tests to the
  front. Worker startup, selection, order and finalization need separate
  checks even if the entry point becomes supported.

The [regression tests](../tests/acceptance/test_datasette.py) use a synthetic
pytest11 entry point with serial pytest and both Burst launchers. They
exercise instance lifetimes, failures, warning filters and disabled tracking.
The optional async cases use installed pytest-asyncio 1.5.0 and AnyIO 4.16.0
with a synthetic project conftest. These checks do not run Datasette.
