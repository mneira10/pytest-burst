import json
import os
import signal
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import bench
import pytest
from suites import EXTRA, FOCUS, SEED, generate
from validation import validate


@pytest.mark.skipif(os.name != "posix", reason="POSIX process groups")
@pytest.mark.parametrize("stuck", [False, True])
def test_launch_timeout_allows_worker_cleanup(monkeypatch, stuck):
    events = []
    original = subprocess.TimeoutExpired("pytest", 1)

    def communicate(timeout):
        events.append(("wait", timeout))
        if timeout == 1:
            raise original
        if stuck:
            raise subprocess.TimeoutExpired("pytest", timeout)

    process = SimpleNamespace(
        pid=42, communicate=communicate, wait=lambda: events.append("reaped")
    )
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: process)
    monkeypatch.setattr(os, "killpg", lambda pid, sig: events.append((pid, sig)))
    with pytest.raises(subprocess.TimeoutExpired) as error:
        bench.launch(["pytest"], None, {}, 1)
    assert error.value is original
    expected = [("wait", 1), (42, signal.SIGINT), ("wait", 6)]
    if stuck:
        expected.append((42, signal.SIGKILL))
    assert events == [*expected, "reaped"]


def test_reproducible_suites(tmp_path):
    assert EXTRA == 100_000
    light = generate(tmp_path / "light", "light", 0, SEED)
    more = generate(tmp_path / "more", "light", 101, SEED)
    skew = generate(tmp_path / "skew", "skew", 101, SEED)
    large = generate(tmp_path / "large", "large-file", 0, SEED)
    generate(tmp_path / "other", "light", 0, SEED + 1)
    assert len(light) == 128
    assert light < more == skew
    assert len(more - light) == 101
    assert len(large) == 10_000
    assert FOCUS in light & more & skew & large
    assert len(list((tmp_path / "large").glob("test_*.py"))) == 1
    assert len(list((tmp_path / "more").glob("test_extra_*.py"))) == 2
    for path in (tmp_path / "light").glob("test_*.py"):
        assert path.read_bytes() == (tmp_path / "more" / path.name).read_bytes()
        assert path.read_bytes() != (tmp_path / "other" / path.name).read_bytes()
    assert (
        sum("time.sleep" in p.read_text() for p in (tmp_path / "skew").glob("*.py"))
        == 1
    )


def run_cli(output, *args):
    return subprocess.run(
        [sys.executable, bench.__file__, "--output", str(output), *args],
        check=False,
        capture_output=True,
        text=True,
        timeout=90,
    )


def test_real_pytest_and_worksteal(tmp_path, monkeypatch):
    monkeypatch.setenv("PYTEST_ADDOPTS", "--collect-only")
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "4")
    out = tmp_path / "cold"
    result = run_cli(out, "--suites", "light", "--extra-tests", "2", "--repeats", "1")
    assert result.returncode == 0, result.stderr
    metadata = json.loads((out / "metadata.json").read_text())
    assert metadata["machine"]["packages"]["pytest"] == pytest.__version__
    assert metadata["machine"]["packages"]["pytest-xdist"]
    rows = [json.loads(line) for line in (out / "raw.jsonl").read_text().splitlines()]
    assert len(rows) == 12
    for row in rows:
        focused = row["scope"] == "focused"
        assert row["passed"] == (1 if focused else 128 + row["extra_tests"])
        assert row["exit_status"] == 0
        assert 0 < row["first_setup_ns"] < row["exit_ns"]
        if focused:
            assert row["first_node"] == FOCUS
        parallel = row["engine"] == "xdist"
        assert row["workers"] == (["gw0", "gw1"] if parallel else [])
        args = ["-n", "auto", "--dist=worksteal"] if parallel else []
        assert row["command"][1:] == args + ([FOCUS] if focused else [])
    assert len({r["node_ids_sha256"] for r in rows}) == 3
    summary = json.loads((out / "summary.json").read_text())
    assert len(summary) == 4
    assert all(s["repetitions"] == 1 for s in summary)


@pytest.mark.parametrize("state", ["cold", "warm"])
def test_cache_isolation_and_priming(tmp_path, state, monkeypatch):
    template = tmp_path / "template"
    template.mkdir()
    (template / "test_state.py").write_text("def test_state(): pass\n")
    launch = bench.launch
    primed = []

    def inspect_state(args, cwd, env, timeout):
        marker = Path(env["HOME"]) / "seen"
        primed.append((marker.exists(), (cwd / ".pytest_cache").exists()))
        marker.touch()
        return launch(args, cwd, env, timeout)

    monkeypatch.setattr(bench, "launch", inspect_state)
    options = SimpleNamespace(
        state=state, repeats=2, workers=2, timeout=30, output=tmp_path
    )
    rows = list(
        bench.series(options, template, {"test_state.py::test_state"}, "serial", False)
    )
    assert [r["kind"] for r in rows] == (["prime"] if state == "warm" else []) + [
        "sample"
    ] * 2
    assert primed == (
        [(False, False), (True, True), (True, True)]
        if state == "warm"
        else [(False, False)] * 2
    )
    assert not (template / ".pytest_cache").exists()


def test_reject_real_skip_even_with_zero_exit(tmp_path, monkeypatch):
    def skip_suite(root, *_):
        root.mkdir()
        (root / "test_bad.py").write_text(
            "import pytest\ndef test_skip(): pytest.skip('negative control')\n"
        )
        return {"test_bad.py::test_skip"}

    monkeypatch.setattr(bench, "generate", skip_suite)
    out = tmp_path / "failed"
    options = SimpleNamespace(
        output=out,
        suites=["light"],
        extra_tests=1,
        seed=SEED,
        engines=["serial"],
        state="cold",
        repeats=1,
        workers=2,
        timeout=30,
    )
    with pytest.raises(ValueError, match="call skipped"):
        bench.run(options)
    assert "skipped" in (out / "failed.log").read_text()
    assert not (out / "raw.jsonl").read_text()
    assert not (out / "summary.json").exists()


def reports(node):
    return f"setup\tpassed\t{node}\ncall\tpassed\t{node}\nteardown\tpassed\t{node}\n"


def worker(index, node, timestamp):
    events = reports(node).replace("call\t", f"execute\t{node}\ncall\t")
    return f"session\tgw{index}\t2\nfirst\t{timestamp}\t{node}\n{events}"


@pytest.fixture
def traces(tmp_path):
    (tmp_path / "controller").write_text(
        "session\tmain\t0\n" + reports("a") + reports("b")
    )
    (tmp_path / "one").write_text(worker(0, "a", 50))
    (tmp_path / "two").write_text(worker(1, "b", 30))
    return tmp_path


def test_first_worker_and_exit_timing(traces):
    row = validate(traces, {"a", "b"}, "xdist", 2, 0, 10, 90)
    assert row["first_node"] == "b"
    assert row["first_setup_ns"] == 20
    assert row["exit_ns"] == 80


@pytest.mark.parametrize(
    ("file", "old", "new"),
    [
        ("one", "execute\ta\n", ""),
        ("one", "execute\ta\n", "execute\ta\n" * 2),
        ("one", "call\tpassed", "call\tfailed"),
        ("one", "teardown\tpassed\ta\n", ""),
        ("one", "first\t50\ta\n", ""),
        ("one", "first\t50", "first\t5"),
        ("one", "gw0\t2", "gw0\t3"),
        ("one", "\ta\n", "\tc\n"),
        ("one", "\ta\n", "\tb\n"),
        ("controller", reports("a"), ""),
        ("controller", reports("b"), reports("b") * 2),
    ],
)
def test_reject_invalid_data(traces, file, old, new):
    path = traces / file
    original = path.read_text()
    assert old in original
    path.write_text(original.replace(old, new))
    with pytest.raises(ValueError):
        validate(traces, {"a", "b"}, "xdist", 2, 0, 10, 90)


def test_reject_bad_exit_or_missing_worker(traces):
    with pytest.raises(ValueError, match="exit status 1"):
        validate(traces, {"a", "b"}, "xdist", 2, 1, 10, 90)
    (traces / "two").unlink()
    with pytest.raises(ValueError, match="missing workers"):
        validate(traces, {"a", "b"}, "xdist", 2, 0, 10, 90)


@pytest.mark.parametrize("engine", ["burst", "burst-pytest"])
def test_proposed_commands_and_warm_guard(tmp_path, engine, monkeypatch):
    monkeypatch.setattr(bench.shutil, "which", lambda program, path: program)
    program = "burst" if engine == "burst" else "pytest"
    assert bench.command(engine, True) == [
        program,
        "-n",
        "auto",
        "--dist=worksteal",
        FOCUS,
    ]
    out = tmp_path / "warm"
    result = run_cli(out, "--engines", engine, "--state", "warm")
    assert result.returncode != 0 and "warm Burst" in result.stderr
    assert not out.exists()


def test_summary_excludes_reference_and_prime():
    rows = [
        {
            "kind": "sample",
            "suite": "light",
            "engine": "serial",
            "state": "warm",
            "scope": "focused",
            "extra_tests": extra,
            "first_setup_ns": i + extra,
            "exit_ns": i * 2 + extra,
        }
        for extra in (0, 10)
        for i in range(30, 0, -1)
    ]
    (summary,) = bench.summarize([*rows, {"kind": "prime"}, {"kind": "reference"}])
    assert summary["repetitions"] == 30
    assert summary["by_extra_tests"][0]["first_setup_ns"] == {"median": 15.5, "p95": 29}
    assert summary["by_extra_tests"][10]["exit_ns"] == {"median": 41, "p95": 68}
    assert summary["first_setup_delta_ns"] == {"median": 10, "p95": 10}
