"""Run one cold invocation in a fresh pytest project, outside the source tree."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import sysconfig
import time
from collections import Counter
from contextlib import nullcontext
from dataclasses import dataclass
from importlib.metadata import entry_points
from pathlib import Path
from textwrap import dedent

import pytest

SERIAL = pytest.param("serial", id="baseline-serial")
XDIST = pytest.param(
    "xdist",
    id="baseline-xdist",
    marks=pytest.mark.skipif(
        not entry_points(group="pytest11", name="xdist"), reason="requires pytest-xdist"
    ),
)
BURST = ("plugin", "native")
CI_ARGS = ("-n", "auto", "--dist=worksteal")

# Each process appends to its own file. Even a repeated call in the same process
# leaves another row. Neither the scheduler nor the pytest reporter writes it.
PROBE = """
import json
import os
import time
from pathlib import Path

def record(request, phase="call"):
    worker = os.environ.get("PYTEST_XDIST_WORKER")
    uid = os.environ.get("PYTEST_XDIST_TESTRUNUID")
    row = dict(nodeid=request.node.nodeid, phase=phase, pid=os.getpid(),
               worker=worker, uid=uid, burst=os.environ.get("PYTEST_BURST_WORKER"),
               xdist=request.config.pluginmanager.hasplugin("xdist"))
    with Path(f"events-{os.getpid()}.jsonl").open("a", encoding="utf-8") as stream:
        print(json.dumps(row), file=stream)
    if worker and phase == "call":
        assert request.getfixturevalue("worker_id") == worker
        assert request.getfixturevalue("testrun_uid") == uid
        assert os.environ["PYTEST_XDIST_WORKER_COUNT"] == "2"

def wait_for(condition, message):
    deadline = time.monotonic() + float(os.environ["PROBE_TIMEOUT"])
    while not condition():
        if time.monotonic() >= deadline:
            raise RuntimeError(message)
        time.sleep(0.02)
"""


@dataclass(frozen=True)
class Event:
    nodeid: str
    phase: str
    pid: int
    worker: str | None
    uid: str | None
    burst: str | None
    xdist: bool


@dataclass
class Result:
    status: int
    output: str
    events: list[Event]

    def check(self, status, expected):
        assert self.status == status, self.output
        self.check_calls(expected)

    def check_calls(self, expected):
        calls = [e.nodeid for e in self.events if e.phase == "call"]
        assert Counter(calls) == Counter(expected), self.events

    def check_workers(self):
        assert self.events
        assert {e.worker for e in self.events} == {"gw0", "gw1"}
        assert len({e.pid for e in self.events}) == 2
        assert len({(e.worker, e.pid) for e in self.events}) == 2
        assert len({e.uid for e in self.events}) == 1
        assert self.events[0].uid


def _executable(scripts, name):
    path = scripts / (name + ".exe" if os.name == "nt" else name)
    if not path.is_file():
        pytest.fail(f"Missing installed executable: {path}")
    return str(path)


def _command(runner, args):
    scripts = Path(sysconfig.get_path("scripts"))
    pytest_cli = _executable(scripts, "pytest")
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
    env.pop("PYTHONPATH", None)
    env.pop("PYTHONHOME", None)
    env.update(
        PATH=os.pathsep.join((str(scripts), env["PATH"])),
        VIRTUAL_ENV=sys.prefix,
        PYTHONNOUSERSITE="1",
        PY_COLORS="0",
        PYTEST_XDIST_AUTO_NUM_WORKERS="2",
        PROBE_TIMEOUT="15",
    )
    if runner in BURST:
        entries = entry_points(group="pytest11", name="burst")
        if not any(ep.value == "pytest_burst.plugin" for ep in entries):
            pytest.fail("Install the pytest-burst wheel with its pytest11 entry point")
        # Exercise installed plugin discovery, even when comparing with xdist
        # in the same venv. A missing Burst option must fail argument parsing.
        if entry_points(group="pytest11", name="xdist"):
            env["PYTEST_ADDOPTS"] = "-p no:xdist -p no:xdist.looponfail"
        burst_cli = _executable(scripts, "burst")
        if runner == "native":
            return [burst_cli, *args], env
    else:
        env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
        if runner == "serial":
            return [pytest_cli, *args], env
        assert runner == "xdist"
        env["PYTEST_ADDOPTS"] = "-p xdist"

    return [pytest_cli, *CI_ARGS, *args], env


def run(tmp_path, runner, files, *args, barrier=False, trace=False, interrupt=False):
    """Start the real console script with no inherited pytest options or plugins."""
    for name, source in {"conftest.py": "", "probe.py": PROBE, **files}.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(dedent(source), encoding="utf-8")
    command, env = _command(runner, args)
    if barrier and runner not in BURST:
        env["PROBE_TIMEOUT"] = "1"
    if trace:
        env["PYTEST_BURST_TRACE"] = "1"

    # Use files to avoid pipe backpressure while waiting for the SIGINT
    # signal point. Pytest progress on stdout can otherwise land between
    # writes of a single scheduler trace on stderr.
    log = tmp_path / "output.log"
    diagnostics = tmp_path / "stderr.log"

    def read_output():
        output = log.read_text(encoding="utf-8", errors="replace")
        if trace:
            output += "\n" + diagnostics.read_text(encoding="utf-8", errors="replace")
        return output

    with (
        log.open("wb") as out,
        diagnostics.open("wb") if trace else nullcontext(subprocess.STDOUT) as err,
        subprocess.Popen(
            command,
            env=env,
            cwd=tmp_path,
            stdout=out,
            stderr=err,
            start_new_session=os.name == "posix",
        ) as process,
    ):
        try:
            if interrupt:
                deadline = time.monotonic() + 20
                while not (tmp_path / "interrupt-now").exists():
                    if process.poll() is not None or time.monotonic() >= deadline:
                        pytest.fail(
                            f"No interrupt signal point reached\n{read_output()}"
                        )
                    time.sleep(0.02)
                process.send_signal(signal.SIGINT)
            process.wait(timeout=45)
        except subprocess.TimeoutExpired:
            pytest.fail(f"{command} timed out\n{read_output()}")
        finally:
            if process.poll() is None:
                if os.name == "posix":
                    os.killpg(process.pid, signal.SIGKILL)
                else:
                    process.kill()
    output = read_output()
    print(" ".join(command), output, sep="\n")
    events = [
        Event(**json.loads(line))
        for stream in tmp_path.glob("events-*.jsonl")
        for line in stream.read_text(encoding="utf-8").splitlines()
    ]
    for event in events:
        assert event.xdist == (runner == "xdist"), event
        if event.worker:
            assert event.burst == ("1" if runner in BURST else None), event
    return Result(process.returncode, output, events)
