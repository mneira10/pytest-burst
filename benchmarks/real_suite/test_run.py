"""Check public selectors only. No timing thresholds or generated workloads."""

import json
import os
import runpy
import subprocess
import sys
from importlib import metadata
from pathlib import Path
from types import SimpleNamespace

import pytest
import run


def test_clean_launch_and_nested_pytest(monkeypatch, tmp_path):
    monkeypatch.setenv("PYTEST_ADDOPTS", "--collect-only")
    monkeypatch.setenv("PYTEST_BURST_EXECUTABLE", "other")
    monkeypatch.setenv("PYTEST_PLUGINS", "other")
    monkeypatch.setenv("PYTHONPATH", "other")
    monkeypatch.setenv("BURST_BENCH_TRACE", "other")
    env = run.bench.environment(tmp_path, tmp_path, "burst-pytest", 2)
    assert "PYTEST_ADDOPTS" not in env
    assert "PYTEST_BURST_EXECUTABLE" not in env
    assert env["PYTEST_PLUGINS"] == "burst_bench_probe,pytest_burst.plugin"
    assert env["PYTHONPATH"] == str(tmp_path / "probe")
    env.update(
        BURST_BENCH_NESTED="1",
        PYTEST_BURST_EXECUTABLE="burst",
        PYTEST_BURST_WORKER="1",
        PYTEST_XDIST_WORKER="gw0",
        PYTEST_XDIST_WORKER_COUNT="2",
        PYTEST_XDIST_TESTRUNUID="outer",
    )
    monkeypatch.setattr(os, "environ", env)
    monkeypatch.setitem(
        sys.modules, "_base_probe", SimpleNamespace(pytest_runtest_call=None)
    )
    runpy.run_path(str(run.HERE / "probe.py"))["_isolate"]()
    assert not any(key.startswith(("BURST_", "PYTEST_")) for key in env)
    assert "PYTHONPATH" not in env


def test_no_parallel_summary_for_mixed_fallbacks():
    rows = [
        {
            "engine": engine,
            "mode": "serial" if engine == "serial" else "parallel",
            "first_setup_ns": 1,
            "exit_ns": 2,
        }
        for engine in run.ENGINES
        for _ in range(30)
    ]
    options = SimpleNamespace(repeats=30, contention="idle")
    assert run.summarize(rows, options)["status"] == "validated"
    rows[-1]["mode"] = "fallback"
    result = run.summarize(rows, options)
    assert result["status"] == "inconclusive"
    assert result["engines"]["burst"] == {"samples": 30, "fallbacks": 1}


@pytest.mark.parametrize("timeout", [True, False])
def test_failed_launch_aborts_without_timings_or_private_data(
    monkeypatch, tmp_path, timeout
):
    commands = []

    def fail(args, cwd, env, timeout_s):
        commands.append(args)
        if timeout:
            raise subprocess.TimeoutExpired(args, timeout_s, output=b"private data")
        return 1, 2, 1, b"private data"

    output = tmp_path / "run.json"
    monkeypatch.setattr(run, "machine", dict)
    monkeypatch.setattr(run.bench, "launch", fail)
    monkeypatch.setattr(run.bench, "command", lambda *args: ["private-command"])
    monkeypatch.setattr(
        sys, "argv", ["run.py", "--output", str(output), "private-target"]
    )
    with pytest.raises(SystemExit) as exc:
        run.main()
    assert exc.value.code == 1
    assert "private" not in output.read_text()
    assert len(commands) == 1
    summary = json.loads(output.read_text())["summary"]
    assert summary["status"] == "inconclusive"
    assert summary["reasons"] == [
        "invocation timed out" if timeout else "validation failed"
    ]
    assert "engines" not in summary


@pytest.mark.parametrize("fallback", [False, True])
def test_installed_commands_and_fallback(tmp_path, fallback, monkeypatch):
    try:
        metadata.distribution("pytest-burst")
    except metadata.PackageNotFoundError:
        pytest.skip("install the Burst wheel for the four-engine smoke checks")
    pytest.importorskip("xdist")
    target = "tests/integration/test_controller.py::"
    # Two node IDs in the same file trigger an explicit pre-dispatch fallback.
    second = (
        target + "test_late_teardown_failure_overrides_passing_reports"
        if fallback
        else "tests/worker/test_worker.py::test_idle_shutdown_never_collects"
    )
    output = tmp_path / "result.json"
    monkeypatch.setenv("PYTEST_BURST_WORKER", "1")
    monkeypatch.setenv("PYTEST_PLUGINS", "not_a_plugin")
    monkeypatch.setenv("PYTEST_ADDOPTS", "--collect-only")
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "5")
    proc = subprocess.run(
        [
            sys.executable,
            run.__file__,
            "--output",
            str(output),
            "--nested-pytest",
            "--repeats",
            "1",
            "--timeout",
            "30",
            target + "test_forwards_ordered_events_and_waits_for_shutdown",
            second,
        ],
        check=False,
        cwd=Path(run.__file__).resolve().parents[2],
        capture_output=True,
        text=True,
        timeout=200,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(output.read_text())
    assert data["selected"] == 2
    assert "test_controller" not in output.read_text()
    assert str(tmp_path) not in output.read_text()
    assert data["summary"]["status"] == "inconclusive"
    assert [row["engine"] for row in data["samples"]] == list(run.ENGINES)
    for row in data["samples"]:
        assert row["calls"] == 2
        assert row["exit_status"] == 0
        assert 0 <= row["first_setup_ns"] <= row["exit_ns"]
        if row["engine"] == "serial":
            assert row["mode"] == "serial" and row["workers"] == 0
        elif fallback and row["engine"].startswith("burst"):
            assert row["mode"] == "fallback" and row["workers"] == 0
            assert "exit_ns" not in data["summary"]["engines"][row["engine"]]
        else:
            assert row["mode"] == "parallel" and row["workers"] == 2
