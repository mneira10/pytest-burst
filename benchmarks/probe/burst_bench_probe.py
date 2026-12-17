"""Execution-only pytest probe. One buffered trace per local process."""

import os
import time
from pathlib import Path

import pytest


@pytest.hookimpl(tryfirst=True)
def pytest_sessionstart(session):
    global trace, first_setup, first_call
    # The real-suite adapter also uses this probe and reads the original format.
    first_call = os.environ.get("BURST_BENCH_STARTS") == "1"
    suffix = f"\t{time.monotonic_ns()}" if first_call else ""
    first_setup = True
    path = Path(os.environ["BURST_BENCH_TRACE"]) / str(os.getpid())
    trace = path.open("a", encoding="utf-8", buffering=65536)
    session.config.add_cleanup(trace.close)
    worker = os.environ.get("PYTEST_XDIST_WORKER", "main")
    count = os.environ.get("PYTEST_XDIST_WORKER_COUNT", "0")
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
    global first_call
    if first_call:
        started = time.monotonic_ns()
        first_call = False
        trace.write(f"execute\t{item.nodeid}\t{started}\n")
    else:
        trace.write(f"execute\t{item.nodeid}\n")


def pytest_runtest_logreport(report):
    trace.write(f"{report.when}\t{report.outcome}\t{report.nodeid}\n")
