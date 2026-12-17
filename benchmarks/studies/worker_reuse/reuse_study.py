"""Measure one Burst worker, comparing exec with a preloaded Linux fork parent."""

import argparse
import json
import os
import platform
import select
import signal
import statistics
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from importlib.metadata import version
from pathlib import Path
from time import monotonic_ns
from uuid import uuid4

HERE = Path(__file__).resolve().parent
TIMEOUT = 30
# Files, cases per file, selection
SUITES = {
    "focused": (1, 128, "test_00.py::test_value[42]"),
    "files": (32, 4, None),
    "params": (1, 128, None),
}


def generate(state, shape):
    suite = state / "suite"
    suite.mkdir()
    (suite / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    files, cases, focus = SUITES[shape]
    assignments = {}
    for i in range(files):
        path = f"test_{i:02}.py"
        (suite / path).write_text(
            f"""import pytest
from study_marker import body

@pytest.mark.parametrize("n", range({cases}))
def test_value(n, request):
    body(request.node.nodeid)
    assert int(str(n)) == n
""",
            encoding="utf-8",
        )
        assignments[path] = [f"{path}::test_value[{n}]" for n in range(cases)]
    return {focus: [focus]} if focus else assignments


def environment(state):
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("PYTEST_", "BURST_", "PYTHON", "XDG_"))
    }
    env.update(
        HOME=str(state),
        TMPDIR=str(state),
        PYTHONPATH=str(HERE.parents[2] / "python"),
        PYTHONNOUSERSITE="1",
        PYTHONHASHSEED="0",
        PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
    )
    return env


@contextmanager
def host(state, mode):
    """One exec or a bounded series of requests to a private template."""
    if mode not in {"serial", "exec", "fork", "inplace", "preloaded"}:
        raise ValueError(mode)
    command = [sys.executable, "-B", str(HERE / "worker_host.py"), mode]
    env = environment(state)
    persistent = mode not in ("exec", "serial")
    process = None

    def run(paths):
        nonlocal process
        uid = uuid4().hex
        (state / "request.json").write_text(
            json.dumps({"paths": list(paths), "uid": uid}), encoding="utf-8"
        )
        output = state / "result.json"
        output.unlink(missing_ok=True)
        fresh = process is None
        start = monotonic_ns()
        if fresh:
            process = subprocess.Popen(
                command,
                env=env,
                cwd=state,
                start_new_session=True,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                bufsize=0,
            )
        process.stdin.write(b"R")
        # Time the completion byte or EOF. Popen.wait(timeout=...) may poll
        # with exponential backoff, biasing only the exec measurements.
        if not select.select([process.stdout], [], [], TIMEOUT)[0]:
            raise TimeoutError(f"{mode} request timed out")
        ack = process.stdout.read(1)
        end = monotonic_ns()
        if ack != (b"K" if persistent else b""):
            raise RuntimeError(f"{mode} host exited before completion")
        if not persistent and process.wait(timeout=TIMEOUT):
            raise RuntimeError(f"{mode} worker failed")
        result = json.loads(output.read_bytes())
        if result["uid"] != uid:
            raise ValueError("stale response")
        forked = result["pid"] != process.pid
        if forked != (mode in ("fork", "preloaded")):
            raise ValueError("unexpected worker identity")
        return dict(result, start=start, end=end, fresh=fresh)

    try:
        yield run
        if process is not None:
            process.stdin.close()
            if process.wait(timeout=TIMEOUT):
                raise RuntimeError(f"{mode} host failed")
    finally:
        if process is not None:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
            process.stdin.close()
            process.stdout.close()


def once(state, mode, paths):
    with host(state, mode) as run:
        return run(paths)


def worker_reports(wire, assignments, failed):
    events = iter(map(json.loads, wire.splitlines()))

    def expect(**expected):
        event = next(events, None)
        if event != expected:
            raise ValueError(f"expected {expected}, received {event}")

    expect(type="ready")
    reports = []
    for i, nodes in enumerate(assignments.values()):
        expect(type="collected", task_id=i, nodeids=nodes)
        for index, node in enumerate(nodes):
            for phase in ("setup", "call", "teardown"):
                event = next(events, {})
                data = event.get("data", {})
                if (
                    event.get("type") != "report"
                    or event.get("task_id") != i
                    or event.get("item_index") != index
                    or data.get("nodeid") != node
                    or data.get("when") != phase
                ):
                    raise ValueError(f"expected {node} {phase}, received {event}")
                reports.append([node, phase, data["outcome"]])
        expect(type="done", task_id=i, exitstatus=int(any(n in failed for n in nodes)))
    if list(events):
        raise ValueError("unexpected trailing worker events")
    return reports


def validate(result, assignments, failed=()):
    """Strictly limited to nonempty selections with passing setup and teardown."""
    nodes = [node for group in assignments.values() for node in group]
    if not nodes or not set(failed) <= set(nodes):
        raise ValueError("invalid selection")
    if result["status"] != int(bool(failed)):
        raise ValueError(f"unexpected status {result['status']}")
    if [node for node, _ in result["bodies"]] != nodes:
        raise ValueError("missing, reordered or duplicate bodies")
    reports = (
        worker_reports(result["wire"], assignments, failed)
        if "wire" in result
        else result["reports"]
    )
    expected = [
        [node, phase, "failed" if phase == "call" and node in failed else "passed"]
        for node in nodes
        for phase in ("setup", "call", "teardown")
    ]
    if reports != expected:
        raise ValueError("reports disagree with expected outcomes")


def timings(result):
    start, end = result["start"], result["end"]
    ready, dispatch = result["ready"], result["dispatched"]
    calls = [t for _, t in result["bodies"]]
    stages = [start]
    row = {}
    if result["fresh"]:
        stages.extend([result["entry"], result["imported"], result["loaded"]])
        row.update(
            python=stages[1] - start,
            pytest=stages[2] - stages[1],
            worker=stages[3] - stages[2],
        )
    stages.extend([dispatch, ready, *calls, end])
    if stages != sorted(stages):
        raise ValueError("out-of-order timestamps")
    return dict(
        row,
        dispatch=dispatch - start,
        init=ready - dispatch,
        pickup=calls[0] - ready,
        first=calls[0] - start,
        total=end - start,
    )


def measure(state, shape, repeats):
    assignments = generate(state, shape)
    validate(once(state, "serial", assignments), assignments)

    def sample(mode, iteration, result):
        validate(result, assignments)
        return dict(shape=shape, mode=mode, iteration=iteration, **timings(result))

    with host(state, "fork") as fork:
        yield sample("prime", 0, fork(assignments))
        for i in range(1, repeats + 1):
            for mode in ("exec", "fork") if i % 2 else ("fork", "exec"):
                result = (
                    fork(assignments)
                    if mode == "fork"
                    else once(state, mode, assignments)
                )
                yield sample(mode, i, result)


def report(rows):
    fields = (
        "python",
        "pytest",
        "worker",
        "dispatch",
        "init",
        "pickup",
        "first",
        "total",
    )
    print(f"{'Median ms':15}" + "".join(f"{name:>10}" for name in fields))
    for shape in SUITES:
        for mode in ("exec", "prime", "fork"):
            group = [r for r in rows if r["shape"] == shape and r["mode"] == mode]
            print(
                f"{shape:8} {mode:6}"
                + "".join(
                    f"{statistics.median(r[key] for r in group) / 1e6:10.2f}"
                    if key in group[0]
                    else f"{'-':>10}"
                    for key in fields
                )
            )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeats", type=int, default=6)
    parser.add_argument(
        "--output", type=Path, help="new JSON Lines file for validated samples"
    )
    args = parser.parse_args()
    if sys.platform != "linux" or not 1 <= args.repeats <= 20:
        parser.error("requires Linux and 1 to 20 pairs per suite")
    rows = []
    for shape in SUITES:
        with tempfile.TemporaryDirectory() as tmp:
            rows.extend(measure(Path(tmp).resolve(), shape, args.repeats))
    if args.output:
        metadata = {
            "python": platform.python_version(),
            "pytest": version("pytest"),
            "platform": platform.platform(),
            "repeats": args.repeats,
        }
        with args.output.open("x", encoding="utf-8") as stream:
            print(json.dumps({"metadata": metadata}), file=stream)
            for row in rows:
                print(json.dumps(row), file=stream)
    report(rows)


if __name__ == "__main__":
    main()
