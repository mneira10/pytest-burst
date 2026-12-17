"""Exercise the native controller boundary with a deliberately faulty worker."""

import json
import os
import subprocess
import sys

import pytest

WORKER = """
import json
import os
from pathlib import Path
import sys

def send(event, **fields):
    print(json.dumps(dict(type=event, **fields)), flush=True)

assert json.loads(input())["type"] == "init"
mode = os.environ["FAULT"]
send("ready")
for line in sys.stdin:
    command = json.loads(line)
    if command["type"] == "shutdown":
        Path("shutdown").touch()
        if mode == "teardown":
            send("error", message="late teardown failure")
            sys.exit(1)
        break
    assert command["type"] == "run"
    task = command["task_id"]
    path = Path(command["path"])
    with open("executed", "a") as log:
        print(path.name, file=log)
    if mode == "crash":
        os._exit(17)
    if mode == "stale":
        other, = [p for p in Path().glob("test_*.py") if p.name != path.name]
        other.write_text("def test_changed(): pass")
    node = str(path) + "::test_it"
    send("collected", task_id=task, nodeids=[node])
    for phase in ("setup", "call", "teardown"):
        report = dict(task_id=task, item_index=0, data=dict(
            nodeid=node, when=phase, outcome="passed",
        ))
        if phase == "call" and mode == "missing":
            continue
        send("report", **report)
        if phase == "call" and mode == "duplicate":
            send("report", **report)
    send("done", task_id=task, exitstatus=0)
"""


def invoke(tmp_path, fault="", *, paths=None):
    package = tmp_path / "pytest_burst"
    package.mkdir()
    (package / "__init__.py").touch()
    (package / "worker.py").write_text(WORKER, encoding="utf-8")
    for name in ["test_a.py", "test_b.py"]:
        (tmp_path / name).write_text("def test_it(): pass")
    request = {
        "type": "run",
        "python": sys.executable,
        "workers": 1,
        "dist": "worksteal",
        "testrun_uid": "integration",
        "paths": paths if paths is not None else ["."],
        "args": [],
    }
    result = subprocess.run(
        [os.environ.get("PYTEST_BURST_EXECUTABLE", "burst"), "--controller"],
        input=json.dumps(request) + "\n",
        text=True,
        cwd=tmp_path,
        check=False,
        env=dict(os.environ, FAULT=fault, PYTHONPATH=str(tmp_path)),
        capture_output=True,
        timeout=15,
    )
    assert result.returncode == 0, result
    events = [json.loads(line) for line in result.stdout.splitlines()]
    assert [e["type"] for e in events].count("finished") == 1, result
    assert events[-1]["type"] == "finished"
    return events


def test_forwards_ordered_events_and_waits_for_shutdown(tmp_path):
    events = invoke(tmp_path)
    assert events[-1]["exitstatus"] == 0, events
    assert (tmp_path / "shutdown").exists()
    assert [e["type"] for e in events[:-1]] == [
        "collected",
        "report",
        "report",
        "report",
        "done",
    ] * 2
    assert {e["worker_id"] for e in events[:-1]} == {"gw0"}
    assert len({e["task_id"] for e in events[:-1]}) == 2


@pytest.mark.parametrize("fault", ["crash", "missing", "duplicate", "stale"])
def test_ambiguous_or_stale_work_stops_without_retry(tmp_path, fault):
    events = invoke(tmp_path, fault)
    assert events[-1]["exitstatus"] == 3, events
    assert events[-2]["type"] == "error"
    assert events[-2]["message"]
    assert not any(e["type"] == "fallback" for e in events)
    assert len((tmp_path / "executed").read_text().splitlines()) == 1


def test_late_teardown_failure_overrides_passing_reports(tmp_path):
    events = invoke(tmp_path, "teardown")
    assert (tmp_path / "shutdown").exists()
    assert events[-1]["exitstatus"] == 3, events
    assert events[-2]["type"] == "error"


def test_multiple_selectors_defer_to_pytest_before_starting_workers(tmp_path):
    events = invoke(tmp_path, paths=["test_a.py::test_it", "test_a.py::test_other"])
    assert [e["type"] for e in events] == ["fallback", "finished"]
    assert not (tmp_path / "executed").exists()
    assert not (tmp_path / "shutdown").exists()
