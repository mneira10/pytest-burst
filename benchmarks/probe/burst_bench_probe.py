"""Execution-only pytest probe. One buffered trace per local process."""

import os
import time
from pathlib import Path

import pytest


def pytest_sessionstart(session):
    global trace, first
    first = True
    path = Path(os.environ["BURST_BENCH_TRACE"]) / str(os.getpid())
    trace = path.open("a", encoding="utf-8", buffering=65536)
    session.config.add_cleanup(trace.close)
    worker = os.environ.get("PYTEST_XDIST_WORKER", "main")
    count = os.environ.get("PYTEST_XDIST_WORKER_COUNT", "0")
    trace.write(f"session\t{worker}\t{count}\n")


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item):
    global first
    if first:
        started = time.monotonic_ns()
        first = False
        trace.write(f"first\t{started}\t{item.nodeid}\n")


def pytest_runtest_call(item):
    trace.write(f"execute\t{item.nodeid}\n")


def pytest_runtest_logreport(report):
    trace.write(f"{report.when}\t{report.outcome}\t{report.nodeid}\n")
