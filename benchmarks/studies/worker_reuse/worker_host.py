"""Private Linux study helper. Only the driver supplies projects and requests."""

from time import monotonic_ns

entry = monotonic_ns()

import pytest

imported = monotonic_ns()

import io
import json
import os
import sys
from pathlib import Path

from pytest_burst.worker import Worker

loaded = monotonic_ns()


# Expose the same first-statement marker to serial pytest and Burst.
def body(nodeid):
    bodies.append((nodeid, monotonic_ns()))


def pytest_runtest_logreport(report):
    # Serial reference only. Use the worker's wire reports for the other runs.
    reports.append((report.nodeid, report.when, report.outcome))


class TimedWorker(Worker):
    def send(self, kind, **fields):
        if kind == "ready":
            self.ready = monotonic_ns()
        super().send(kind, **fields)


def execute(request, serial):
    global bodies, reports
    bodies, reports = [], []
    paths = request["paths"]
    args = ["-q", "-o", f"cache_dir={Path.cwd().parent}/cache-{request['uid']}"]
    if serial:
        status = pytest.main(args + paths, plugins=[sys.modules[__name__]])
        return {"status": status, "bodies": bodies, "reports": reports}

    os.environ.update(
        PYTEST_BURST_WORKER="1",
        PYTEST_XDIST_WORKER="gw0",
        PYTEST_XDIST_WORKER_COUNT="1",
        PYTEST_XDIST_TESTRUNUID=request["uid"],
    )
    commands = [{"type": "init", "args": args}]
    commands.extend(
        {"type": "run", "task_id": i, "path": path} for i, path in enumerate(paths)
    )
    commands.append({"type": "shutdown"})
    stream = io.StringIO("".join(json.dumps(cmd) + "\n" for cmd in commands))
    events = io.StringIO()
    worker = TimedWorker(stream, events)
    worker.start()
    return {
        "status": worker.shutdown_status,
        "bodies": bodies,
        "ready": worker.ready,
        "wire": events.getvalue(),
    }


def main():
    mode = sys.argv[1]
    state = Path.cwd()
    # Reserve a single-byte completion channel, independent of pytest capture.
    ack = os.dup(1)
    with open(os.devnull, "w") as sink:
        os.dup2(sink.fileno(), 1)
    sys.modules["study_marker"] = sys.modules[__name__]
    if mode == "preloaded":
        # Negative control: simulate a dependency imported by the template.
        sys.path.insert(0, str(state / "vendor"))
        import study_dep  # noqa: F401

    while os.read(0, 1):
        if mode in ("fork", "preloaded"):
            if len(os.listdir("/proc/self/task")) != 1:
                raise RuntimeError("refusing to fork a multithreaded template")
            pid = os.fork()
            if pid:
                _, status = os.waitpid(pid, 0)
                code = os.waitstatus_to_exitcode(status)
                if code:
                    raise RuntimeError(f"worker exit code {code}")
                os.write(ack, b"K")
                continue

        dispatched = monotonic_ns()
        request = json.loads((state / "request.json").read_bytes())
        os.chdir(state / "suite")
        sys.path[:0] = [os.getcwd(), str(state / "vendor")]
        result = execute(request, mode == "serial")
        result.update(
            uid=request["uid"],
            pid=os.getpid(),
            entry=entry,
            imported=imported,
            loaded=loaded,
            dispatched=dispatched,
        )
        (state / "result.json").write_text(json.dumps(result), encoding="utf-8")
        if mode != "inplace":
            # Normal interpreter exit runs atexit and other finalizers.
            return
        os.write(ack, b"K")


if __name__ == "__main__":
    main()
