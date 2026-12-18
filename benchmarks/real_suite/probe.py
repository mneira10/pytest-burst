"""Execution-only adapter for the shared probe, copied beside it at launch."""

import json
import os
import time
from pathlib import Path

import _base_probe as base
import pytest

SUBTEST_REPORT = getattr(pytest, "SubtestReport", ())


def _isolate():
    # The controller needs these until it starts workers or decides to fall
    # back. In an executor the probe is already open and plugins are loaded.
    for key in (
        "PYTEST_PLUGINS",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD",
        "PYTEST_XDIST_AUTO_NUM_WORKERS",
        "PYTEST_BURST_EXECUTABLE",
        "PYTHONPATH",
        "BURST_BENCH_TRACE",
        "BURST_BENCH_PLUGIN_DIR",
    ):
        os.environ.pop(key, None)
    if os.environ.pop("BURST_BENCH_NESTED", None):
        for key in (
            "PYTEST_BURST_WORKER",
            "PYTEST_XDIST_WORKER",
            "PYTEST_XDIST_WORKER_COUNT",
            "PYTEST_XDIST_TESTRUNUID",
        ):
            os.environ.pop(key, None)


def _save_assignment():
    # The donor can release a suffix after the first setup. Read the list
    # once its ownership is final, before moving on to the next assignment.
    if burst_worker and current is not None:
        selected.extend(i.nodeid for i in current)


def pytest_sessionstart(session):
    global burst_worker, current, selected, first_call, rerunfailures
    base.pytest_sessionstart(session)
    first_call = None
    rerunfailures = False
    if directory := os.environ.get("BURST_BENCH_PLUGIN_DIR"):
        manager = session.config.pluginmanager
        plugins = sorted(
            (manager.get_name(plugin), dist.project_name)
            for plugin, dist in manager.list_plugin_distinfo()
            if manager.get_name(plugin) not in {"burst", "xdist", "xdist.looponfail"}
        )
        rerunfailures = ("rerunfailures", "pytest-rerunfailures") in plugins
        path = Path(directory) / os.environ.get("PYTEST_XDIST_WORKER", "main")
        session.config.add_cleanup(
            lambda: path.write_text(json.dumps([plugins, first_call]), encoding="utf-8")
        )
    burst_worker = os.environ.get("PYTEST_BURST_WORKER") == "1"
    current = None
    selected = []
    if "PYTEST_XDIST_WORKER" in os.environ or not session.config.getoption(
        "numprocesses", default=None
    ):
        _isolate()

    def finish():
        _save_assignment()
        # Streaming workers replace session.items per file. An idle placement
        # worker retains the full collection but never enters the setup hook.
        nodes = (
            selected
            if burst_worker and current is not None
            else [i.nodeid for i in session.items]
        )
        data = [session.testscollected, burst_worker, nodes]
        base.trace.write("finish\t" + json.dumps(data) + "\n")

    session.config.add_cleanup(finish)


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item):
    global current
    base.pytest_runtest_setup(item)
    if current is not item.session.items:
        if current is None:
            _isolate()  # Also cover an executor after controller fallback.
        _save_assignment()
        current = item.session.items


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_call(item):
    global first_call
    if first_call is None:
        first_call = time.monotonic_ns()
    base.pytest_runtest_call(item)


def pytest_runtest_logreport(report):
    # A pytest 9 subtest shares its parent's node ID and call phase. Only the
    # actual subtest report type can introduce an extra report for that call.
    phase = report.when
    xfail = hasattr(report, "wasxfail")
    if isinstance(report, SUBTEST_REPORT):
        if phase != "call":
            raise ValueError("unexpected subtest report phase")
        phase = "subtest"
    elif phase == "subtest":
        raise ValueError("unexpected subtest report type")
    elif phase == "deferred_setup":
        raise ValueError("unexpected setup report type")
    elif (
        phase == "setup"
        and rerunfailures
        and first_call is not None
        and getattr(report, "rerun", None) == 0
        and report.outcome == "passed"
        and not xfail
    ):
        # pytest-rerunfailures buffers phase reports for marked items even
        # when the first attempt passes. Controllers have no local call.
        phase = "deferred_setup"
    elif not xfail:
        return base.pytest_runtest_logreport(report)
    outcome = "x" + report.outcome if xfail else report.outcome
    base.trace.write(f"{phase}\t{outcome}\t{report.nodeid}\n")
