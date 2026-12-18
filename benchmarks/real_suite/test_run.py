"""Check public selectors only. No timing thresholds or generated workloads."""

import io
import json
import os
import runpy
import subprocess
import sys
from collections import Counter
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


def test_probe_counts_only_retained_items_after_a_split(monkeypatch):
    trace = io.StringIO()
    base = SimpleNamespace(
        trace=trace,
        pytest_sessionstart=lambda session: None,
        pytest_runtest_setup=lambda item: None,
        pytest_runtest_call=None,
    )
    monkeypatch.setitem(sys.modules, "_base_probe", base)
    monkeypatch.setattr(
        os, "environ", {"PYTEST_BURST_WORKER": "1", "PYTEST_XDIST_WORKER": "gw0"}
    )
    probe = runpy.run_path(str(run.HERE / "probe.py"))
    cleanup = []
    session = SimpleNamespace(
        config=SimpleNamespace(add_cleanup=cleanup.append), testscollected=3
    )
    probe["pytest_sessionstart"](session)
    for names in (["tiny"], ["first", "kept", "transferred"]):
        session.items = [SimpleNamespace(nodeid=n, session=session) for n in names]
        probe["pytest_runtest_setup"](session.items[0])
    session.items.pop()  # Acknowledged removal from the donor's live queue.
    probe["pytest_runtest_setup"](session.items[1])
    cleanup.pop()()
    assert json.loads(trace.getvalue().split("\t")[1]) == [
        3,
        True,
        ["tiny", "first", "kept"],
    ]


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


def test_grouped_selectors_use_normalized_paths_and_opaque_parameters():
    first = "test_a.py::test_one[a::b]"
    assert run.grouped_selectors([first, "test_b.py", "./test_a.py::test_one[a::c]"])
    assert not run.grouped_selectors([first, "./" + first, "test_b.py::test_two"])


def test_probe_rejects_subtest_phase_on_an_ordinary_report(monkeypatch):
    monkeypatch.setitem(sys.modules, "_base_probe", SimpleNamespace())
    probe = runpy.run_path(str(run.HERE / "probe.py"))
    with pytest.raises(ValueError, match="subtest report type"):
        probe["pytest_runtest_logreport"](SimpleNamespace(when="subtest"))


@pytest.mark.parametrize(
    "plugin, local, attempt, phase",
    [
        ("pytest-rerunfailures", True, 0, "deferred_setup"),
        ("pytest-rerunfailures", True, 1, "setup"),
        ("pytest-rerunfailures", False, 0, "setup"),
        ("other", True, 0, "setup"),
    ],
)
def test_probe_recognizes_buffered_first_attempt_only(
    monkeypatch, tmp_path, plugin, local, attempt, phase
):
    trace = io.StringIO()
    base = SimpleNamespace(
        trace=trace,
        pytest_sessionstart=lambda session: None,
        pytest_runtest_call=lambda item: None,
        pytest_runtest_logreport=lambda report: trace.write("setup\tpassed\ta\n"),
    )
    monkeypatch.setitem(sys.modules, "_base_probe", base)
    monkeypatch.setattr(os, "environ", {"BURST_BENCH_PLUGIN_DIR": str(tmp_path)})
    probe = runpy.run_path(str(run.HERE / "probe.py"))
    manager = SimpleNamespace(
        list_plugin_distinfo=lambda: [(None, SimpleNamespace(project_name=plugin))],
        get_name=lambda p: "rerunfailures",
    )
    config = SimpleNamespace(
        pluginmanager=manager, add_cleanup=lambda f: None, getoption=lambda *a, **k: 2
    )
    probe["pytest_sessionstart"](SimpleNamespace(config=config))
    if local:
        probe["pytest_runtest_call"](None)
    report = SimpleNamespace(when="setup", nodeid="a", outcome="passed", rerun=attempt)
    probe["pytest_runtest_logreport"](report)
    assert trace.getvalue() == f"{phase}\tpassed\ta\n"


@pytest.mark.skipif(pytest.version_tuple[0] < 9, reason="built-in pytest subtests")
def test_subtest_reports_match_across_serial_and_xdist(tmp_path, monkeypatch):
    pytest.importorskip("xdist")
    monkeypatch.chdir(tmp_path)
    (tmp_path / "test_example.py").write_text(
        "import unittest\n"
        "import pytest\n"
        "class Example(unittest.TestCase):\n"
        "    def test_loop(self):\n"
        "        for i in range(2):\n"
        "            with self.subTest(i=i):\n"
        "                assert i < 2\n"
        "def test_cases(subtests):\n"
        "    with subtests.test('skip'):\n"
        "        pytest.skip('not available')\n"
        "    with subtests.test('xfail'):\n"
        "        pytest.xfail('known issue')\n"
    )
    options = SimpleNamespace(
        selectors=["test_example.py"],
        targets=["test_example.py"],
        workers=2,
        nested_pytest=False,
        timeout=30,
    )
    expected = run.invoke(options, "serial", "collect")
    reference, row = run.invoke(options, "serial", "reference", expected)
    assert row["calls"] == 2
    assert reference["test_example.py::Example::test_loop"][1:-2] == [
        ("subtest", "passed"),
        ("subtest", "passed"),
    ]
    assert reference["test_example.py::test_cases"][1:-2] == [
        ("subtest", "skipped"),
        ("subtest", "xskipped"),
    ]
    _, row = run.invoke(options, "xdist", "sample", expected, reference)
    assert row["calls"] == 2


CONTROLLER = "tests/integration/test_controller.py::"
FIRST = CONTROLLER + "test_forwards_ordered_events_and_waits_for_shutdown"
SECOND = CONTROLLER + "test_late_teardown_failure_overrides_passing_reports"
OTHER = "tests/worker/test_worker.py::test_idle_shutdown_never_collects"


@pytest.mark.parametrize(
    ("targets", "expected", "mode", "active"),
    [
        pytest.param([FIRST, OTHER], [FIRST, OTHER], "parallel", None, id="streaming"),
        pytest.param([FIRST, SECOND], [FIRST, SECOND], "parallel", 1, id="grouped"),
        pytest.param(
            [FIRST, OTHER, SECOND],
            [FIRST, OTHER, SECOND],
            "parallel",
            2,
            id="interleaved",
        ),
        # Pytest collects the repeated node only once. Burst must defer to
        # that decision before dispatch instead of running a duplicate.
        pytest.param(
            [FIRST, OTHER, FIRST], [FIRST, OTHER], "fallback", 1, id="duplicate"
        ),
    ],
)
def test_installed_commands_and_fallback(
    tmp_path, targets, expected, mode, active, monkeypatch
):
    try:
        metadata.distribution("pytest-burst")
    except metadata.PackageNotFoundError:
        pytest.skip("install the Burst wheel for the four-engine smoke checks")
    pytest.importorskip("xdist")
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
            *targets,
        ],
        check=False,
        cwd=Path(run.__file__).resolve().parents[2],
        capture_output=True,
        text=True,
        timeout=200,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(output.read_text())
    assert data["selected"] == len(expected)
    assert data["selection_sha256"] == run.digest(Counter(expected))
    assert "test_controller" not in output.read_text()
    assert str(tmp_path) not in output.read_text()
    assert data["summary"]["status"] == "inconclusive"
    assert [row["engine"] for row in data["samples"]] == list(run.ENGINES)
    for row in data["samples"]:
        assert row["calls"] == len(expected)
        assert row["exit_status"] == 0
        assert 0 <= row["first_setup_ns"] <= row["exit_ns"]
        if row["engine"] == "serial":
            assert row["mode"] == "serial" and row["workers"] == 0
        elif row["engine"] == "xdist":
            assert row["mode"] == "parallel" and row["workers"] == 2
        else:
            assert row["mode"] == mode
            assert row["workers"] == (0 if mode == "fallback" else 2)
            if active is not None:
                assert row["active_executors"] == active
            summary = data["summary"]["engines"][row["engine"]]
            assert summary["fallbacks"] == int(mode == "fallback")
            assert ("exit_ns" in summary) == (mode == "parallel")
