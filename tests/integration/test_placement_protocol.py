"""A faulty worker must not turn a partial placement into a successful run."""

import json
import os
import subprocess
import sys

import pytest

WORKER = """
import json
import os
import sys

def send(kind, **data):
    print(json.dumps(dict(type=kind, **data)), flush=True)

assert json.loads(input())["type"] == "init"
send("ready")
fault = os.environ["FAULT"]
for line in sys.stdin:
    cmd = json.loads(line)
    if cmd["type"] == "shutdown":
        break
    task = cmd["task_id"]
    if cmd["type"] == "collect_placement":
        if fault == "batch":
            send("prepared", task_id=task, nodeids=["a"], splittable=True)
        send("placement", task_id=task, items=[["a", "pair"], ["b", "pair"], ["c", None]],
             usage_errors=["invalid selector"] if fault == "usage" else [])
        if fault == "duplicate":
            send("placement", task_id=task, items=[])
        if fault == "early":
            send("report", task_id=task, data=dict(nodeid="a", when="setup", outcome="passed"))
        send("done", task_id=task, exitstatus=5 if fault == "empty" else 0)
    else:
        with open("dispatched", "a") as out:
            print(json.dumps(cmd), file=out)
        send("collected", task_id=task, nodeids=[] if fault == "wrong" else ["a", "b", "c"])
        send("done", task_id=task, exitstatus=0)
"""


@pytest.mark.parametrize(
    ("fault", "message"),
    [
        ("batch", "missing placement acknowledgement"),
        ("duplicate", "duplicate collected"),
        ("early", "extra or duplicate report"),
        ("empty", "inconsistent placement collection status"),
        ("usage", "inconsistent placement collection status"),
        ("wrong", "wrong placement unit"),
        ("missing", "missing setup report"),
    ],
)
def test_fail_closed(tmp_path, fault, message):
    package = tmp_path / "pytest_burst"
    package.mkdir()
    (package / "__init__.py").touch()
    (package / "worker.py").write_text(WORKER, encoding="utf-8")
    request = {
        "type": "run",
        "python": sys.executable,
        "workers": 1,
        "dist": "loadgroup",
        "testrun_uid": "placement",
        "paths": ["."],
        "args": [],
    }
    result = subprocess.run(
        ["burst", "--controller"],
        input=json.dumps(request) + "\n",
        env=dict(os.environ, FAULT=fault, PYTHONPATH=str(tmp_path)),
        cwd=tmp_path,
        text=True,
        capture_output=True,
        timeout=20,
        check=True,
    )
    events = [json.loads(line) for line in result.stdout.splitlines()]
    assert events[-1] == {"type": "finished", "exitstatus": 3}
    assert events[-2]["type"] == "error"
    assert message in events[-2]["message"]
    assert all(e["type"] != "fallback" for e in events)
    log = tmp_path / "dispatched"
    if fault in ("wrong", "missing"):
        (unit,) = [json.loads(line) for line in log.read_text().splitlines()]
        assert unit["indices"] == [0, 1, 2]
        assert unit["next_index"] is None
    else:
        assert not log.exists()
