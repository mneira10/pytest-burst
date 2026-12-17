"""Execution-only pytest probe. One buffered trace per local process."""

import os
import time
from pathlib import Path

import pytest


@pytest.hookimpl(tryfirst=True)
def pytest_sessionstart(session):
    global trace, first_setup, first_call, track_bodies
    # The real-suite adapter also uses this probe and reads the original format.
    track_bodies = os.environ.get("BURST_BENCH_STARTS") == "1"
    first_call = track_bodies
    suffix = f"\t{time.monotonic_ns()}" if first_call else ""
    first_setup = True
    path = Path(os.environ["BURST_BENCH_TRACE"]) / str(os.getpid())
    trace = path.open("a", encoding="utf-8", buffering=65536)
    session.config.add_cleanup(trace.close)
    worker = os.environ.get("PYTEST_XDIST_WORKER", "main")
    count = os.environ.get("PYTEST_XDIST_WORKER_COUNT", "0")
    if (
        track_bodies
        and worker != "main"
        and os.environ.get("PYTEST_BURST_WORKER") != "1"
    ):
        raise pytest.UsageError("startup benchmark requires Burst workers")
    trace.write(f"session\t{worker}\t{count}{suffix}\n")


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item):
    global first_setup
    if first_setup:
        started = time.monotonic_ns()
        first_setup = False
        trace.write(f"first\t{started}\t{item.nodeid}\n")


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_call(item):
    if not track_bodies:
        trace.write(f"execute\t{item.nodeid}\n")


def record_body(nodeid):
    """The generated startup tests call this as their first statement."""
    global first_call
    if not track_bodies:
        return
    if first_call:
        started = time.monotonic_ns()
        first_call = False
        trace.write(f"execute\t{nodeid}\t{started}\n")
    else:
        trace.write(f"execute\t{nodeid}\n")


def pytest_runtest_logreport(report):
    trace.write(f"{report.when}\t{report.outcome}\t{report.nodeid}\n")
