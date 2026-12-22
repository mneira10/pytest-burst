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

[Module doctests](doctest.md) switch worksteal to full collection with
`loadfile`. Explicit placement modes keep their usual grouping.

When you select several distinct node IDs in the same file, worksteal uses
the full `loadfile` collection path. Every worker passes the original arguments
to pytest in order, including parameter IDs containing spaces, brackets or
`::`. An invalid selector stops all files before execution. After workers agree,
each file forms one unit and idle workers can steal unstarted units. The
streaming file checks and opt-in file splitting do not apply to this path.
Loadfile can use [its own duration history](history.md#loadfile).
Explicit placement modes keep their normal keys.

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

## Automatic workers for explicit files

If your tests and collection are independent of the worker count and worker
identity, use `--burst-auto-files` with `--dist=loadfile` to avoid starting
more workers than explicitly named Python files.

```sh
burst --dist=loadfile --burst-auto-files test_cart.py
pytest -n auto --dist=loadfile --burst-auto-files test_cart.py::test_buy test_stock.py
```

In a project without collection hooks, other worker plugins or a worker
override, the first command starts one Burst worker. The second starts at
most two. Distinct node IDs with the same file spelling count once. Pytest
still gets all arguments in order. Filters can leave some workers idle.
The flag affects only controller planning. Keep it out of shared `addopts`
when also running xdist, which can reject the unknown Burst option.

The limit applies after `--maxprocesses` and only to CPU-based `-n auto`.
Fixed counts, `-n 0` and `PYTEST_XDIST_AUTO_NUM_WORKERS` retain their usual
behavior. Use `--maxprocesses` for a fixed ceiling. Directories, implicit
`testpaths`, `--pyargs`, package initializers, aliases such as
`./test_cart.py`, module doctests, project hooks and supported third-party
worker plugins keep the usual count.
The flag leaves other distribution modes and automatic switches to
`loadfile` alone. Existing serial fallback rules still apply.

Use the default when you need all workers to check each other's collection.
For instance, parametrizing a test by `PYTEST_XDIST_WORKER` can produce
different IDs on different workers. A single worker cannot detect that
disagreement. Imports run on fewer workers and `PYTEST_XDIST_WORKER_COUNT`
reflects the actual count. Burst cannot check these dependencies without
running project code.

## Python packages and modules

Use `burst --pyargs my_package` to select a regular top-level package or
`pytest -n 2 --pyargs my_checks::test_one` to select a test in a top-level
Python module. Worksteal switches to `loadfile`. Explicit placement modes
keep their usual grouping. Each worker starts pytest with the same names
so pytest loads initial conftests and resolves the selection itself. With
no positional arguments, pytest reads module names from `testpaths`.

Burst checks for a single Python source location in the working directory,
pytest's configured `pythonpath` or the environment's site-packages.
Ambiguous imports, namespace packages, dotted names and mixed filesystem
selections use serial pytest. Looking up a dotted name could import its
parent during preflight. The usual plugin and conftest checks still apply.
If a worker resolves different targets or loads different startup conftests,
Burst stops before running tests.

## Project collection hooks

With a single supported `pytest_collection_modifyitems` in an already loaded
`conftest.py`, keep using `pytest -n auto --dist=worksteal` or `burst`. After
the normal preflight checks, Burst announces the switch to `--dist=loadfile`
and names the conftest. Each worker runs pytest collection once with all
the requested paths. For example, this hook can drop a test based on a test
in a different file.

```python
def pytest_collection_modifyitems(config, items):
    if any(item.name == "test_live" for item in items):
        drop = [item for item in items if item.name == "test_stub"]
        items[:] = [item for item in items if item not in drop]
        config.hook.pytest_deselected(items=drop)
```

Pytest applies the hook alongside `-k`, `-m` and `--deselect` in normal hook
order. Workers must agree on the final ordered IDs and file keys before any
test starts. Burst keeps files whole.
With one worker the complete order is preserved, including interleaved files.
Use `-n 0` when a hook or import must run only once in the controller.

Automatic switching is deliberately limited. Burst checks the loaded function
and its source without calling it. It recognizes a top-level definition,
optionally decorated with `@pytest.hookimpl(tryfirst=True)` or `trylast=True`,
using simple loops, comprehensions, item names and IDs, list operations,
marks such as `item.add_marker(pytest.mark.slow)` and the deselection call
above. The conftest can also contain imports, function definitions and simple
constant assignments. Wrappers, conditional registration, project helper
calls, I/O in the hook, custom options and reads of worker state or
`config.option` keep worksteal serial. So do other unsupported hooks and
conftests that workers might miss at startup.

Burst also recognizes a hook consisting of one loop that adds a mark based
on the closest mark's positional arguments. With pytest-cov installed,
this hook pauses coverage during a test's call when its closest `xfail`
has no positional arguments or its first argument is truthy.

```python
import pytest

def pytest_collection_modifyitems(items):
    for item in items:
        mark = item.get_closest_marker("xfail")
        if mark and (not mark.args or mark.args[0]):
            item.add_marker(pytest.mark.no_cover)
```

Use a literal marker name, the guard shown above and a bare mark on the
same item. Pytest runs the hook as written. For instance, a nonempty string
is truthy here even if pytest evaluates it as a false `xfail` condition.
Other reads of marker arguments keep worksteal serial.

This syntax check cannot prove repeatability. Keep imports, item metadata
and marks deterministic. An explicit placement mode still allows more
complex `pytest_collection_modifyitems` hooks if all other checks pass.
Choose it only when the hook can safely run once on every worker.

## Project file exclusions

When an already loaded `conftest.py` defines a supported `collect_ignore`
list, worksteal switches to `loadfile`. Explicit placement modes keep their
usual grouping. Each worker gives pytest the original targets so an explicit
file, node ID or directory still takes precedence over an exclusion. Pytest
applies the nearest list to discovered children, relative to the conftest
that defines it. A nested empty list can override a parent's exclusions.

```python
import sys

collect_ignore = ["generated"]
if sys.version_info[:2] < (3, 14):
    collect_ignore.append("test_new_syntax.py")
```

Use a literal list of relative paths. Burst also recognizes a single
`append` or `extend` per Python version guard using `<` or `>=` with a
major and minor version. A guard can use a directly imported boolean
defined by such a comparison in an already loaded Python module. Burst
checks the source and loaded values before dispatch. Computed paths,
other conditions, `collect_ignore_glob`, custom `pytest_ignore_collect`
hooks and conftests workers might miss at startup keep the run serial.

## Nested conftests

Pytest loads a file such as `services/cart/tests/conftest.py` only when it
collects that directory. Burst reads its syntax before dispatch, without
importing it. The run stays parallel in every mode, including streaming
`worksteal`, if the file contains only these top-level statements.

- Imports, except `*`.
- Undecorated functions and `pytest.fixture` definitions. Fixtures can use
  any scope, `autouse`, `params` and `pytest.param`.
- Assignments of a value without a call to a single name.

```python
import pytest
from shop.testing import Cart

CURRENCY = "EUR"

@pytest.fixture
def cart():
    with Cart(CURRENCY) as cart:
        yield cart
```

Hooks, `pytest_plugins`, `collect_ignore`, classes, conditions and calls at
the top level keep the run serial. So does any other name starting with
`pytest_` or `__`. For example, move `DATA = Path(__file__).parent` into a
fixture. Nested conftests also need serial pytest with `--pyargs`,
`--doctest-modules`, `consider_namespace_packages`, Hypothesis,
pytest-asyncio or AnyIO.

Two directories can contain packages or helper modules with the same import
name. One pytest process would use the first or report a mismatch. Burst
runs serially if these nested conftests belong to or directly import them.

Keep imports free of side effects. Each worker imports only the conftests
for files it collects, and earlier tests may already have run. An import
error in a nested conftest fails the run after those tests finish.

If a project falls back for another nested conftest, pass its directory
explicitly so pytest loads it at startup. The usual checks for loaded
conftests then apply.

## Execution and limits

- Each worker collects the full selection once before execution. This costs
  startup time and memory per worker. Imports and collection hooks run in
  every worker. Already loaded conftests may use
  `pytest_collection_modifyitems` in these modes. Other preflight checks
  still apply, including those for unknown plugins and [nested conftests](#nested-conftests).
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
- With multiple workers, Rust starts with the largest units by item count
  and keeps collection order within each unit. When all units fit in two
  slots per worker, it prefers pairing larger reservations with smaller
  active units if that lowers the peak item count. Equal-sized short files
  can use [loadfile history](history.md#loadfile) to break a tie.
- Only the last test of a unit needs the next unit for fixture teardown.
  When work is still available, workers running eight or more items wait
  until just before that test to reserve another unit. A shorter unit
  with more than one item also waits if the remaining choices could all be
  taken by workers waiting to reserve. Until then, a faster worker may take
  the next unit. Once given to pytest, the next item is fixed, even if the
  last test is slow.
- Idle workers can steal only entire unclaimed units. Set
  `PYTEST_BURST_TRACE=1` to see assignments and steals, identified by the
  first node ID in a unit.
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
runtime reconciles the normal report sequence through `done`.

`run_placement_deferred` assigns the same whole unit without a `next_index`.
After all but its last item, the worker sends a `checkpoint` with the task
ID and completed count. The runtime verifies all preceding reports through
teardown. The coordinator immediately replies with `placement_lookahead`,
the same task ID and a reserved `next_index` or null. This internal exchange
neither permits a batch transfer nor authorizes running another unit.
Cancellation can send `shutdown` instead, in which case the worker exits
without running the last item or sending `done`. The streaming `run`
command is unchanged.
