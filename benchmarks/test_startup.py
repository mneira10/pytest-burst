import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import startup


def test_build_uses_the_reported_executable(tmp_path, monkeypatch):
    package = tmp_path / "python" / "pytest_burst"
    package.mkdir(parents=True)
    (package / "plugin.py").touch()
    stale = tmp_path / "target" / "release" / startup.BINARY
    stale.parent.mkdir(parents=True)
    stale.write_bytes(b"old")
    binary = tmp_path / "other-target" / startup.BINARY
    binary.parent.mkdir()
    binary.write_bytes(b"current")
    messages = [
        {
            "reason": "compiler-artifact",
            "target": {"name": "burst"},
            "executable": str(binary),
        },
        {"reason": "build-finished", "success": True},
    ]
    monkeypatch.setattr(startup, "ROOT", tmp_path)
    monkeypatch.setattr(
        startup.subprocess,
        "run",
        lambda *a, **kw: SimpleNamespace(
            stdout="\n".join(map(json.dumps, messages)).encode()
        ),
    )
    startup.build(tmp_path / "saved")
    assert (tmp_path / "saved" / startup.BINARY).read_bytes() == b"current"
    messages.pop(0)
    with pytest.raises(ValueError, match="one Burst executable"):
        startup.build(tmp_path / "missing")


def test_score_rewards_starting_every_shard():
    row = {
        "controller_session_ns": 20,
        "worker_session_ns": {"gw0": 40, "gw1": 60, "gw2": 50},
        "worker_call_ns": {"gw0": 80, "gw1": 110, "gw2": 80},
    }
    assert startup.timings(row) == {
        "first_call_ns": 80,
        "mean_call_ns": 90,
        "all_call_ns": 110,
        "mean_startup_ns": 30,
        "mean_pickup_ns": 40,
        "score_ns": 100,
    }


def test_paired_rounds_and_weighted_median(monkeypatch):
    options = SimpleNamespace(repeats=3, suites=["wide", "params"], cooldown=2)
    pauses = []
    monkeypatch.setattr(startup, "time", SimpleNamespace(sleep=pauses.append))

    def fake_sample(build, shape, options):
        call = (100 if shape == "wide" else 400) + build
        row = {
            "controller_session_ns": 10,
            "first_setup_ns": 40,
            "worker_session_ns": {"gw0": 30},
            "worker_call_ns": {"gw0": call},
            "exit_ns": 5000,
        }
        return dict(row, **startup.timings(row))

    monkeypatch.setattr(startup, "sample", fake_sample)
    rows = list(startup.rounds({"baseline": 20, "candidate": 0}, options))
    assert pauses == [2] * (len(rows) - 1)
    assert [row["build"] for row in rows[:8]] == [
        "baseline",
        "candidate",
        "candidate",
        "baseline",
        "candidate",
        "baseline",
        "baseline",
        "candidate",
    ]
    rows[-1]["score_ns"] += 3000
    result = startup.summarize(rows, options)
    assert result["candidate"]["score_ns"] == 200
    assert result["baseline"]["rounds_ns"] == [220, 220, 1220]
    assert result["baseline"]["score_ns"] == 220
    assert result["baseline"]["mad_ns"] == 0


def test_paired_changes_compare_the_same_round_and_do_not_count_ties():
    summary = {
        "baseline": {"rounds_ns": [200, 500, 100, 700]},
        "candidate": {"rounds_ns": [210, 400, 100, 550]},
    }
    assert startup.paired_change(summary) == {
        "median_delta_ns": -50,
        "faster_rounds": 2,
        "rounds": 4,
    }


def test_reusable_build_and_bad_run(tmp_path, monkeypatch):
    # No toolchain or wheel required for the harness tests.
    def fake_build(folder):
        package = folder / "pytest_burst"
        package.mkdir(parents=True)
        (package / "__init__.py").touch()
        (package / "plugin.py").write_text("# source")
        (folder / startup.BINARY).write_bytes(b"executable")

    def fake_launch(args, cwd, env, timeout):
        assert args[1:] == ["-n", "auto", "--dist=worksteal"]
        assert env["BURST_BENCH_STARTS"] == "1"
        assert env["PYTEST_XDIST_AUTO_NUM_WORKERS"] == "2"
        assert "PYTEST_ADDOPTS" not in env
        assert Path(env["PYTEST_BURST_EXECUTABLE"]).read_bytes() == b"executable"
        assert not (cwd / ".pytest_cache").exists()
        trace = Path(env["BURST_BENCH_TRACE"])
        reports = "setup\tpassed\t{}\ncall\tpassed\t{}\nteardown\tpassed\t{}\n"
        controller = "session\tmain\t0\t12\n"
        for i, node in enumerate(["a", "b"]):
            events = reports.format(node, node, node)
            controller += events
            events = events.replace("call\t", f"execute\t{node}\t50\ncall\t")
            (trace / str(i)).write_text(
                f"session\tgw{i}\t2\t20\nfirst\t45\t{node}\n" + events
            )
        (trace / "main").write_text(controller)
        return 10, 100, 0, b""

    monkeypatch.setenv("PYTEST_ADDOPTS", "--collect-only")
    monkeypatch.setattr(startup, "build", fake_build)
    monkeypatch.setattr(startup.bench, "launch", fake_launch)
    monkeypatch.setattr(startup.start_suites, "generate", lambda *args: {"a", "b"})
    out = tmp_path / "results"
    out.mkdir()
    options = SimpleNamespace(
        against=None,
        output=out,
        suites=["wide"],
        workers=2,
        repeats=1,
        cooldown=0,
        timeout=3,
        large=False,
    )
    startup.run(options, tmp_path / "first")
    result = json.loads((out / "results.json").read_text())
    assert result["summary"]["candidate"]["score_ns"] == 40
    assert result["samples"][0]["worker_passed"] == {"gw0": 1, "gw1": 1}
    assert startup.fingerprint(out / "build") == result["builds"]["candidate"]
    options.against = out
    options.output = tmp_path / "second"
    options.output.mkdir()
    monkeypatch.setattr(startup.start_suites, "generate", lambda *args: {"a", "b", "c"})
    with pytest.raises(ValueError, match="expected 3"):
        startup.run(options, tmp_path / "next")
    assert not (options.output / "results.json").exists()

    extra = out / "build" / "sitecustomize.py"
    extra.write_text("# also importable via PYTHONPATH")
    with pytest.raises(ValueError, match="saved build no longer matches"):
        startup.run(options, tmp_path / "extra")
    extra.unlink()
    (out / "build" / "pytest_burst" / "plugin.py").write_text("# accidental edit")
    with pytest.raises(ValueError, match="saved build no longer matches"):
        startup.run(options, tmp_path / "edited")
    (out / "results.json").write_text("{}")
    with pytest.raises(ValueError, match="missing or invalid build hash"):
        startup.run(options, tmp_path / "invalid")
