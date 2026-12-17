# Keeping related pytest tests on one worker

Use an explicit distribution mode when tests must share a worker. Both
installed commands accept the same modes.

```sh
pytest -n 2 --dist=loadfile
pytest -n 2 --dist=loadscope
burst -n 2 --dist=loadgroup
```

With pytest-xdist also installed, use `pytest -p no:xdist -n 2 --dist=loadgroup`
to select Burst, or `-p no:burst` to select xdist. The `burst` command disables
xdist itself. Both `burst` and `pytest -n auto` default to streaming worksteal.

When you select several distinct node IDs in the same file, worksteal uses
the full `loadfile` collection path. Every worker passes the original arguments
to pytest in order, including parameter IDs containing spaces, brackets or
`::`. An invalid selector stops all files before execution. After workers agree,
each file forms one unit and idle workers can steal unstarted units. The
streaming file checks, duration history and opt-in file splitting do not
apply to this path. Explicit placement modes keep their normal keys. Preflight
still checks the requested mode, so a conftest with
`pytest_collection_modifyitems` needs an explicit placement mode.

| Mode | Tests kept together |
| --- | --- |
| `loadfile` | All selected tests with the same pytest file path, including every class. |
| `loadscope` | All methods of the same pytest class. Free functions in the same module form a separate unit. |
| `loadgroup` | All tests with the same combined `xdist_group` name, even across files. Each unmarked item is independent. |

Only `loadgroup` uses group marks. Burst registers the marker for
`--strict-markers`, including in serial runs. It reads inherited marks,
parameter marks and marks added during collection. For example, in a shared
`conftest.py` a fixture can place different parameters on different workers.

```python
import pytest

@pytest.fixture(scope="session", params=[
    pytest.param("east", marks=pytest.mark.xdist_group("east")),
    pytest.param("west", marks=pytest.mark.xdist_group(name="west")),
])
def region(request):
    return request.param
```

A test using `region` and marked `@pytest.mark.xdist_group("db")` belongs to
`db_east` or `db_west` depending on its parameter. The shared `db` mark
doesn't merge those units. As in xdist, Burst uses the first positional
argument, the `name` keyword, or `"default"` when neither is present. It
converts names to strings, removes duplicates, sorts and joins with `_`.
A single mark named `db_east` therefore matches the pair `db` and `east`.
Pytest's node IDs are preserved.

## Execution and limits

- Each worker collects the full selection once before execution. This costs
  startup time and memory per worker. Imports and collection hooks run in
  every worker. Already loaded conftests may use
  `pytest_collection_modifyitems` in these modes. Other preflight checks
  still apply, including those for unknown plugins and unloaded conftests.
- When you mix Python files, node IDs and directories, Burst can skip
  rebuilding unrelated sibling collectors for each file. For example,
  `burst --dist=loadfile a.py b.py::test_x sub/` keeps all three paths
  available when pytest reuses the parent directory report. Pytest still
  selects the named test, collects the contents of `sub/` normally and
  sees the full selection in argument order. Custom collection hooks that
  can observe siblings keep pytest's usual directory traversal.
- Rust compares the ordered node IDs and placement keys from all workers
  before dispatch. A disagreement or collection error stops the run. The
  manifest must fit the worker protocol's 64 MiB event limit. Keep imports
  and parameter generation deterministic. Matching IDs cannot detect
  different parameter values hidden behind the same explicit ID.
- Like xdist, parallel runs report selected outcomes and can omit the serial
  terminal's deselection count. A fully deselected run exits with code 5.
  A missing node exits with code 4. Burst reports the same collection
  diagnostic only once across workers.
- Rust schedules whole units, largest item counts first, preserving
  collection order within each unit. Each worker reserves up to one more
  unit so pytest sees the actual next item for fixture teardown. Idle
  workers can steal only entire unclaimed units. Set `PYTEST_BURST_TRACE=1`
  to see assignments and steals, identified by the first node ID in a unit.
- A single unit can use only one worker. Different units may use the same
  worker. Worker assignments and execution order can differ from xdist.
  Pytest controls fixture caching. Session fixtures are local to a worker,
  and other fixtures can be set up again when their scope or parameter
  changes.
- `-n 0` runs serially. Options such as `--collect-only` and `-x` still
  use regular pytest with a diagnostic before parallel work starts.
  A worker crash, lost report or invalid acknowledgement fails the run.
  Burst never retries an uncertain assignment.

## Worker protocol

After `ready`, `collect_placement` requests the selected paths and mode.
The worker returns `placement` with ordered pairs of node ID and key
(`null` for an independent item) and any `usage_errors`, then collection
reports and `done`. The coordinator forwards distinct `usage_error` messages
for pytest to display after worker shutdown.
No tests may run during this task. Each subsequent `run_placement` has a
new task ID, a list of collection indices and an optional `next_index`
for fixture teardown. Only the listed indices may run. The coordinator
checks the worker's `collected` acknowledgement against that unit and the
runtime reconciles the normal report sequence through `done`. The streaming
`run` command is unchanged.
