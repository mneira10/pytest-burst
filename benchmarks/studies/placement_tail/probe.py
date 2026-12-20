"""Staged as burst_bench_probe only inside the diagnostic namespace."""

import json
import os
from pathlib import Path
from time import monotonic_ns

import _real_probe as real

pytest_runtest_setup = real.pytest_runtest_setup
pytest_runtest_call = real.pytest_runtest_call
pytest_runtest_logreport = real.pytest_runtest_logreport


def pytest_sessionstart(session):
    config = session.config
    worker = os.environ.get("PYTEST_XDIST_WORKER", "main")
    path = Path(os.environ["BURST_BENCH_TRACE"]).parent / "profiles" / str(os.getpid())
    data = {
        "worker": worker,
        "session_ns": monotonic_ns(),
        "requested": config.option.dist,
    }
    real.pytest_sessionstart(session)  # Also removes the probe environment in workers.

    def save():
        data["dist"] = config.option.dist
        with path.open("x", encoding="utf-8") as stream:
            json.dump(data, stream)

    config.add_cleanup(save)
    if worker == "main":
        return

    # Observe the whole hook call including wrappers. Keep the real adapter's
    # four hooks and its independent trace of executions and reports intact.
    protocols = data["protocols"] = []

    def before(name, impls, kwargs):
        # Let pytest finish unsupported executions normally. Reject the
        # observation afterwards, without raising inside a project hook.
        if name == "pytest_collection":
            if "collection_start" in data:
                data["invalid"] = True
            data["collection_start"] = monotonic_ns()
        elif name == "pytest_runtest_protocol":
            following = kwargs.get("nextitem")
            protocols.append(
                {
                    "node": kwargs["item"].nodeid,
                    "following": following.nodeid if following is not None else None,
                    "start": monotonic_ns(),
                }
            )
        elif name == "pytest_runtest_call":
            if (
                not protocols
                or protocols[-1]["node"] != kwargs["item"].nodeid
                or "call_start" in protocols[-1]
            ):
                data["invalid"] = True
            else:
                protocols[-1]["call_start"] = monotonic_ns()

    def after(outcome, name, impls, kwargs):
        if data.get("invalid"):
            return
        if name == "pytest_collection":
            data["collection_end"] = monotonic_ns()
            # Use the loadfile key itself, even when IDs contain extra '::'.
            data["manifest"] = [(item.nodeid, str(item.path)) for item in session.items]
        elif name == "pytest_runtest_protocol":
            protocols[-1]["end"] = monotonic_ns()
        elif name == "pytest_runtest_call":
            protocols[-1]["call_end"] = monotonic_ns()

    config.add_cleanup(config.pluginmanager.add_hookcall_monitoring(before, after))
