"""Private adapter staged as burst_bench_probe only for generated suites."""

import json
import os
from pathlib import Path
from time import monotonic_ns

import _base_probe as base
import pytest

pytest_runtest_setup = base.pytest_runtest_setup
pytest_runtest_call = base.pytest_runtest_call
pytest_runtest_logreport = base.pytest_runtest_logreport


@pytest.hookimpl(tryfirst=True)
def pytest_sessionstart(session):
    started = monotonic_ns()
    base.pytest_sessionstart(session)
    path = Path(os.environ["BURST_TIMELINE"]) / str(os.getpid())
    events = []
    data = {
        "session_ns": started,
        "burst": os.environ.get("PYTEST_BURST_WORKER") == "1",
        "events": events,
    }
    session.config.add_cleanup(
        lambda: path.write_text(json.dumps(data), encoding="utf-8")
    )
    if "PYTEST_XDIST_WORKER" not in os.environ:
        return

    # Observe complete pluggy calls without registering collection hooks or
    # changing their results. One protocol encloses one call in these suites.
    event = None

    def before(name, impls, kwargs):
        nonlocal event
        if name in ("pytest_collection", "pytest_runtest_protocol"):
            event = {"start_ns": monotonic_ns()}
        elif name == "pytest_runtest_call":
            event["call_start_ns"] = monotonic_ns()

    def after(outcome, name, impls, kwargs):
        if name == "pytest_runtest_call":
            event["call_end_ns"] = monotonic_ns()
        elif name in ("pytest_collection", "pytest_runtest_protocol"):
            event["end_ns"] = monotonic_ns()
            if name == "pytest_collection":
                # Burst can replace session.items on the very next assignment.
                event["collected"] = [item.nodeid for item in session.items]
            else:
                event["nodeid"] = kwargs["item"].nodeid
            events.append(event)

    undo = session.config.pluginmanager.add_hookcall_monitoring(before, after)
    session.config.add_cleanup(undo)
