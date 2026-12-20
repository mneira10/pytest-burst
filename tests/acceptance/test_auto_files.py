"""Worker starts and actual calls under opt-in automatic loadfile planning."""

import subprocess
from importlib.metadata import entry_points
from textwrap import dedent

import pytest

from .project import BURST, _command

LIMIT = "--burst-auto-files"
FILE = "test_one.py"
FIRST = FILE + "::test_id[first]"
LAST = FILE + "::test_id[last::[2]]"
FAIL = FILE + "::test_fail"

# Give the controller deterministic CPU discovery even on single-core CI.
# Record worker startup independently of whether the worker gets a test.
STARTS = """
import os
from pathlib import Path

if os.environ.get("PYTEST_BURST_WORKER") == "1":
    worker = os.environ["PYTEST_XDIST_WORKER"]
    count = os.environ["PYTEST_XDIST_WORKER_COUNT"]
    Path(f"start-{os.getpid()}").write_text(f"{worker}/{count}")
else:
    os.sched_getaffinity = lambda pid: {0, 1, 2}
"""

SOURCE = """
import os
from pathlib import Path
import pytest

def visit(request, worker_id, testrun_uid):
    assert worker_id == os.environ.get("PYTEST_XDIST_WORKER", "master")
    assert testrun_uid == os.environ.get("PYTEST_XDIST_TESTRUNUID", "focused") == "focused"
    with Path(f"calls-{worker_id}").open("a") as calls:
        print(request.node.nodeid, file=calls)

@pytest.mark.parametrize("value", [1, 2], ids=["first", "last::[2]"])
def test_id(value, request, worker_id, testrun_uid):
    visit(request, worker_id, testrun_uid)
    assert value

def test_fail(request, worker_id, testrun_uid):
    visit(request, worker_id, testrun_uid)
    assert False, "focused failure"
"""


def launch(
    root, runner, *args, workers, status=0, override=None, hook="", fallback=False
):
    (root / "conftest.py").write_text(STARTS + dedent(hook))
    (root / "pytest.ini").write_text("[pytest]\ntestpaths = test_one.py\n")
    if not (root / FILE).exists():
        (root / FILE).write_text(SOURCE)
    cmd, env = _command(runner, ["--dist=loadfile", "--testrunuid=focused", *args])
    # Other installed worker plugins deliberately disable the file limit.
    # Keep the usual installed entry points in the pytest / xdist matrix.
    if any(
        ep.name not in {"burst", "xdist", "xdist.looponfail"}
        for ep in entry_points(group="pytest11")
    ):
        env.update(PYTEST_DISABLE_PLUGIN_AUTOLOAD="1", PYTEST_ADDOPTS="-p burst")
    if override is None:
        del env["PYTEST_XDIST_AUTO_NUM_WORKERS"]
    else:
        env["PYTEST_XDIST_AUTO_NUM_WORKERS"] = override
    result = subprocess.run(
        cmd,
        check=False,
        cwd=root,
        env=env,
        timeout=45,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    assert result.returncode == status, result.stdout
    fell_back = "falling back to regular pytest" in result.stdout
    assert fell_back == fallback, result.stdout
    assert sorted(p.read_text() for p in root.glob("start-*")) == [
        f"gw{i}/{workers}" for i in range(workers)
    ], result.stdout
    calls = {
        p.name.removeprefix("calls-"): p.read_text().splitlines()
        for p in root.glob("calls-*")
    }
    return calls, result.stdout


@pytest.mark.parametrize("runner", BURST)
def test_interleaved_selectors_keep_file_order(tmp_path, runner):
    (tmp_path / "suite").mkdir()
    (tmp_path / "suite/test_two.py").write_text(SOURCE)
    other = FIRST.replace(FILE, "suite/test_two.py")
    calls, output = launch(tmp_path, runner, LIMIT, LAST, other, FIRST, workers=2)
    assert sorted(calls.values()) == [[other], [LAST, FIRST]]
    assert "3 passed" in output


@pytest.mark.parametrize("runner", BURST)
def test_failure_after_grouped_selection(tmp_path, runner):
    calls, output = launch(
        tmp_path, runner, LIMIT, LAST, FAIL, FIRST, workers=1, status=1
    )
    assert calls == {"gw0": [LAST, FAIL, FIRST]}
    assert "focused failure" in output and "1 failed" in output and "2 passed" in output


@pytest.mark.parametrize("runner", BURST)
def test_missing_node_stops_before_dispatch(tmp_path, runner):
    missing = FILE + "::test_missing"
    calls, output = launch(tmp_path, runner, LIMIT, FIRST, missing, workers=1, status=4)
    assert not calls
    assert "not found" in output and output.count(missing) == 1


@pytest.mark.parametrize("runner", BURST)
@pytest.mark.parametrize(
    ("options", "override", "workers"),
    [
        (("-n2",), None, 2),
        (("-n0",), None, 0),
        ((), "2", 2),
        (("--maxprocesses=2",), "3", 2),
    ],
    ids=["fixed", "serial", "override", "maximum"],
)
def test_explicit_counts(tmp_path, runner, options, override, workers):
    calls, output = launch(
        tmp_path, runner, LIMIT, *options, FIRST, workers=workers, override=override
    )
    assert calls == {"gw0" if workers else "master": [FIRST]}
    assert "1 passed" in output


@pytest.mark.parametrize(
    ("args", "override", "message"),
    [
        ((), "invalid", "PYTEST_XDIST_AUTO_NUM_WORKERS must be positive"),
        ((), "0", "PYTEST_XDIST_AUTO_NUM_WORKERS must be positive"),
        (("--maxprocesses=0",), None, "--maxprocesses must be positive"),
    ],
)
def test_invalid_counts(tmp_path, args, override, message):
    calls, output = launch(
        tmp_path, "native", LIMIT, *args, FIRST, workers=0, status=4, override=override
    )
    assert not calls and message in output


@pytest.mark.parametrize("runner", BURST)
def test_default_still_detects_worker_dependent_collection(tmp_path, runner):
    (tmp_path / FILE).write_text(
        SOURCE
        + """
@pytest.mark.parametrize("value", [os.environ["PYTEST_XDIST_WORKER"]])
def test_vary(value):
    pytest.fail("unexpected dispatch")
"""
    )
    calls, output = launch(tmp_path, runner, FILE, workers=3, status=3)
    assert not calls and "different tests or placement keys" in output


def test_opt_in_retains_comparison_for_project_hooks(tmp_path):
    hook = """
        def pytest_collection_modifyitems(items):
            if os.environ["PYTEST_XDIST_WORKER"] == "gw1":
                items.reverse()
    """
    calls, output = launch(
        tmp_path, "plugin", LIMIT, FIRST, LAST, workers=3, status=3, hook=hook
    )
    assert not calls and "different tests or placement keys" in output


def test_unsupported_hook_keeps_serial_fallback(tmp_path):
    calls, output = launch(
        tmp_path,
        "native",
        LIMIT,
        FIRST,
        workers=0,
        fallback=True,
        hook="def pytest_collection_finish(session): pass",
    )
    assert calls == {"master": [FIRST]}
    assert "pytest_collection_finish" in output


@pytest.mark.parametrize(
    "args",
    [
        pytest.param((), id="testpaths"),
        pytest.param((".",), id="directory"),
        pytest.param(("./" + LAST, FIRST), id="alias"),
        pytest.param(("--pyargs", "test_one"), id="pyargs"),
        pytest.param(("--dist=loadgroup", FILE), id="loadgroup"),
        pytest.param(("--dist=loadscope", FILE), id="loadscope"),
        pytest.param(("--dist=worksteal", FILE), id="streaming"),
        pytest.param(("--dist=worksteal", FIRST, LAST), id="grouped"),
        pytest.param(("--dist=worksteal", "--doctest-modules", FILE), id="switch"),
    ],
)
def test_other_selections(tmp_path, args):
    calls, output = launch(tmp_path, "native", LIMIT, "-k", "first", *args, workers=3)
    assert list(calls.values()) == [[FIRST]]
    assert ("switching from" in output) == ("--doctest-modules" in args)


def test_maximum_preserves_single_worker_order(tmp_path):
    (tmp_path / "test_two.py").write_text(SOURCE)
    other = FIRST.replace(FILE, "test_two.py")
    calls, _ = launch(
        tmp_path, "plugin", LIMIT, "--maxprocesses=1", LAST, other, FIRST, workers=1
    )
    assert calls == {"gw0": [LAST, other, FIRST]}


def test_absolute_and_relative_selectors_are_aliases(tmp_path):
    absolute = str(tmp_path / LAST)
    calls, _ = launch(tmp_path, "native", LIMIT, FIRST, absolute, workers=3)
    assert list(calls.values()) == [[FIRST, LAST]]
