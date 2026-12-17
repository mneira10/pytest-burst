"""Substitute for the native executable in isolated controller tests only."""

import io
import json
import os
import signal
import sys
from pathlib import Path

import pytest


def emit(kind, **fields):
    print(json.dumps({"type": kind, **fields}), file=wire, flush=True)


class Reporter:
    def pytest_configure(self, config):
        self.config = config

    def pytest_collection_finish(self, session):
        emit("collected", nodeids=[item.nodeid for item in session.items], **task)

    def pytest_collectreport(self, report):
        if not report.passed:
            self.report("collect_report", report)

    def pytest_runtest_logreport(self, report):
        self.report("report", report)

    def report(self, kind, report):
        data = self.config.hook.pytest_report_to_serializable(
            config=self.config, report=report
        )
        emit(kind, data=data, **task)


if __name__ == "__main__":
    # Preserve a private protocol descriptor even during pytest's fd capture.
    wire = os.fdopen(os.dup(sys.stdout.fileno()), "w", encoding="utf-8")
    sys.stdout = io.StringIO()

    assert sys.argv[1:] == ["--controller"]
    request = json.loads(sys.stdin.readline())
    assert request["type"] == "run"
    assert not sys.stdin.read()
    assert "PYTEST_ADDOPTS" not in os.environ
    Path("request.json").write_text(json.dumps(request))
    print("coordinator diagnostic", file=sys.stderr)
    mode = os.environ.get("FAKE_MODE")
    task = {"worker_id": "gw1", "task_id": 1}
    if mode == "interrupt":

        def interrupt(signum, frame):
            Path("cancelled").touch()
            sys.exit(0)

        signal.signal(signal.SIGINT, interrupt)
        os.kill(os.getppid(), signal.SIGINT)
        signal.pause()
    elif mode == "crash":
        sys.exit(17)
    elif mode == "invalid":
        print("bad json", file=wire)
    elif mode == "error":
        emit("error", message="worker disappeared")
        emit("finished", exitstatus=3)
    elif mode == "usage":
        emit("finished", exitstatus=4)
    elif mode == "dropped":
        emit("collected", nodeids=["test_file.py::test_once"], **task)
        emit("finished", exitstatus=0)
    elif mode in ("fallback", "late", "dirty"):
        if mode == "late":
            emit("collected", nodeids=["test_file.py::test_once"], **task)
        emit("fallback", message="unsupported target")
        emit("finished", exitstatus=0)
        if mode == "dirty":
            sys.exit(7)
    else:
        os.environ.update(
            PYTEST_BURST_WORKER="1",
            PYTEST_XDIST_WORKER="gw1",
            PYTEST_XDIST_WORKER_COUNT=str(request["workers"]),
            PYTEST_XDIST_TESTRUNUID=request["testrun_uid"],
        )
        status = pytest.main(request["args"] + request["paths"], plugins=[Reporter()])
        if status == pytest.ExitCode.INTERNAL_ERROR:
            print(sys.stdout.getvalue(), file=sys.stderr)
        emit("done", exitstatus=status, **task)
        emit("finished", exitstatus=status)
