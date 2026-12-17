"""Smoke tests for an installed pytest-burst wheel in an active environment."""

import shutil
import subprocess
from importlib.metadata import distribution, entry_points
from pathlib import Path

import pytest


def test_installed_entry_points(pytestconfig):
    # The outer pytest process runs developer tests, never the Burst controller.
    assert not pytestconfig.pluginmanager.hasplugin("burst")
    dist = distribution("pytest-burst")
    plugins = dist.entry_points.select(group="pytest11", name="burst")
    assert [plugin.value for plugin in plugins] == ["pytest_burst.plugin"]

    # A developer's cargo install on PATH must not mask a missing wheel script.
    binary = shutil.which("burst")
    assert binary is not None
    installed_files = {file.locate().resolve() for file in dist.files or ()}
    assert Path(binary).resolve() in installed_files


@pytest.mark.parametrize(
    "command",
    [
        ("pytest", "-n", "auto", "--dist=worksteal"),
        ("burst", "test_example.py::test_installed"),
    ],
)
def test_installed_commands(command, tmp_path, monkeypatch):
    for name in (
        "PYTHONPATH",
        "PYTEST_ADDOPTS",
        "PYTEST_BURST_EXECUTABLE",
        "PYTEST_BURST_WORKER",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD",
        "PYTEST_PLUGINS",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "2")
    if entry_points(group="pytest11", name="xdist"):
        monkeypatch.setenv("PYTEST_ADDOPTS", "-p no:xdist -p no:xdist.looponfail")
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (tmp_path / "test_example.py").write_text(
        "def test_installed():\n"
        "    with open('runs', 'a') as log:\n"
        "        log.write('x')\n",
        encoding="utf-8",
    )
    subprocess.run(command, cwd=tmp_path, check=True, timeout=60)
    assert (tmp_path / "runs").read_bytes() == b"x"
