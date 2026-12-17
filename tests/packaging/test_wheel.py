"""Exercise the installed commands with ordinary pytest plugin discovery."""

import os
import shutil
import subprocess
from importlib.metadata import distribution, entry_points
from pathlib import Path

import pytest

WORKSTEAL = ("-n", "auto", "--dist=worksteal")
# Ordinary CI runs this file before and after adding xdist. The release smoke
# script also runs an xdist-only baseline and requires each exact plugin set.
PLUGINS = os.environ.get(
    "BURST_SMOKE_PLUGINS",
    "both" if entry_points(group="pytest11", name="xdist") else "burst",
)


def check_script(dist, name):
    path = shutil.which(name)
    assert path is not None
    files = {file.locate().resolve() for file in dist.files or ()}
    assert Path(path).resolve() in files
    return files


def test_installed_entry_points(pytestconfig):
    # The outer pytest process runs developer tests, never the Burst controller.
    assert not pytestconfig.pluginmanager.hasplugin("burst")
    assert PLUGINS in {"xdist", "burst", "both"}
    for name in ("xdist", "burst"):
        plugins = entry_points(group="pytest11", name=name)
        assert len(plugins) == int(PLUGINS in {name, "both"})

    check_script(distribution("pytest"), "pytest")
    if PLUGINS == "xdist":
        return
    # A checkout on sys.path or a cargo install on PATH must not mask a
    # missing module or script in the installed wheel.
    dist = distribution("pytest-burst")
    files = check_script(dist, "burst")
    (plugin,) = dist.entry_points.select(group="pytest11", name="burst")
    assert plugin.value == "pytest_burst.plugin"
    assert Path(plugin.load().__file__).resolve() in files


def commands():
    if PLUGINS == "xdist":
        yield ("pytest", *WORKSTEAL), "xdist"
        return
    if PLUGINS == "both":
        yield ("pytest", *WORKSTEAL), "ambiguous"
        yield ("pytest", "-p", "no:burst", *WORKSTEAL), "xdist"
        yield (
            ("pytest", "-p", "no:xdist", "-p", "no:xdist.looponfail", *WORKSTEAL),
            "burst",
        )
    else:
        yield ("pytest", *WORKSTEAL), "burst"
    yield ("burst",), "burst"
    yield ("burst", "test_a.py::test_installed"), "burst"


# Record calls from the bodies themselves. Each file must run exactly once,
# even if one worker could finish both before the other finished starting.
PROBE = """
import os
import time
from pathlib import Path

def test_installed(request, worker_id, testrun_uid):
    with Path(__file__).with_suffix(".run").open("x") as out:
        print(worker_id, os.getpid(), testrun_uid, file=out)
    assert worker_id == os.environ["PYTEST_XDIST_WORKER"]
    assert testrun_uid == os.environ["PYTEST_XDIST_TESTRUNUID"]
    assert os.environ["PYTEST_XDIST_WORKER_COUNT"] == "2"
    assert os.environ.get("PYTEST_BURST_WORKER") == {burst!r}
    assert request.config.pluginmanager.hasplugin("xdist") == {xdist!r}
    deadline = time.monotonic() + 15
    while len(list(Path.cwd().glob("*.run"))) < {count}:
        assert time.monotonic() < deadline, "second worker never entered a test"
        time.sleep(0.02)
"""


@pytest.mark.parametrize(
    "command,engine",
    list(commands()),
    ids=lambda v: " ".join(v) if isinstance(v, tuple) else v,
)
def test_installed_commands(command, engine, tmp_path):
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
    env.pop("PYTHONPATH", None)
    env.pop("PYTHONHOME", None)
    env["PYTEST_XDIST_AUTO_NUM_WORKERS"] = "2"
    selected = "test_a.py::test_installed" in command
    expected = {"test_a.run"} if selected else {"test_a.run", "test_b.run"}
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    source = PROBE.format(
        burst="1" if engine == "burst" else None,
        xdist=engine == "xdist",
        count=len(expected),
    )
    for name in ("test_a.py", "test_b.py"):
        (tmp_path / name).write_text(source, encoding="utf-8")
    result = subprocess.run(
        command,
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    output = result.stdout + result.stderr
    runs = list(tmp_path.glob("*.run"))
    if engine == "ambiguous":
        assert result.returncode == pytest.ExitCode.USAGE_ERROR, output
        assert "-p no:burst" in output and "-p no:xdist" in output
        assert not runs
        return
    assert result.returncode == 0, output
    assert "falling back" not in output
    assert {path.name for path in runs} == expected
    workers, pids, uids = zip(*(path.read_text().split() for path in runs), strict=True)
    assert set(workers) <= {"gw0", "gw1"}
    assert len(set(workers)) == len(set(pids)) == len(expected)
    assert len(set(uids)) == 1
