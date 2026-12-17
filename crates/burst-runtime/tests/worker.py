"""Test double installed only in the subprocess's temporary working directory."""

import json
import os
import sys
import time
from pathlib import Path


def send(kind, **fields):
    print(json.dumps({"type": kind, **fields}), flush=True)


def gate():
    while not Path("release").exists():
        time.sleep(0.01)


worker = os.environ["PYTEST_XDIST_WORKER"]
Path(worker).write_text(str(os.getpid()))
assert os.environ["PYTEST_BURST_WORKER"] == "1"
assert os.environ["PYTEST_XDIST_TESTRUNUID"] == "runtime-δοκιμή"
assert int(worker[2:]) < int(os.environ["PYTEST_XDIST_WORKER_COUNT"])
if Path("block-init").exists():
    gate()
init = json.loads(sys.stdin.readline())
assert init["type"] == "init"
mode, count = init["args"]
assert count == os.environ["PYTEST_XDIST_WORKER_COUNT"]
if mode == "slow" and worker == "gw0":
    gate()
if mode == "stderr":
    print("ordinary diagnostic", file=sys.stderr, flush=True)
if mode != "missing-ready":
    send("ready")
if mode == "duplicate-ready":
    send("ready")

for line in sys.stdin:
    command = json.loads(line)
    if command["type"] == "shutdown":
        assert command == {"type": "shutdown"}
        if mode == "hang":
            gate()
        if mode == "late-error":
            send("error", message="session fixture teardown failed")
        Path(worker + ".closed").touch()
        sys.exit(7 if mode == "bad-exit" else 0)

    assert command["type"] == "run"
    task = command["task_id"]
    path = command["path"]
    with open(worker + ".runs", "a", encoding="utf-8") as log:
        print(task, path, file=log)
    if path == "inherited-pipes":
        import subprocess

        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(15)"])
        Path("descendant").write_text(str(child.pid))
        os._exit(23)
    if path == "crash":
        os._exit(23)
    if path == "block":
        gate()
    if path == "error":
        send("error", message="worker failed")
        continue
    if path == "truncated":
        sys.stdout.write('{"type":"done","task_id":1,"exitstatus":0}')
        sys.exit(0)
    if path in {"noise", "invalid", "script"}:
        # Inject raw wire events, including malformed frames.
        sys.stdout.buffer.write(Path(path).read_bytes())
        sys.stdout.buffer.flush()
        continue
    send("collected", task_id=task, nodeids=[path])
    for phase in ("setup", "call", "teardown"):
        send(
            "report",
            task_id=task,
            item_index=0,
            data={"nodeid": path, "when": phase, "outcome": "passed"},
        )
    send("done", task_id=task, exitstatus=0)

sys.exit("unexpected stdin EOF")
