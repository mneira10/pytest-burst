"""Local fixtures only. No network, upstream checkouts or timing assertions."""

import json
import re
import shlex
import subprocess
import sys
import tempfile
from collections import Counter
from importlib import metadata
from types import SimpleNamespace

import local
import measure
import pytest
import score


def test_one_upstream_invocation_per_pin():
    assert 20 <= len(local.PROJECTS) <= 30
    assert len({p["repo"].lower() for p in local.PROJECTS.values()}) == len(
        local.PROJECTS
    )
    for project in local.PROJECTS.values():
        assert re.fullmatch(r"[\w.-]+/[\w.-]+", project["repo"])
        assert re.fullmatch("[a-f0-9]{40}", project["revision"])
        assert re.fullmatch(r"[.\w/-]+#L\d+-L\d+", project["evidence"])
        assert (
            project.get("group")
            or project.get("extras")
            or project.get("requirements")
            or project.get("deps")
        )
        upstream = shlex.split(project["command"])
        assert upstream[:1] == ["pytest"] or upstream[:3] == ["python", "-m", "pytest"]
        assert measure.command(project, "xdist") == [*upstream, "-p", "no:burst"]
        assert measure.command(project, "serial") == [
            *upstream,
            "-p",
            "no:burst",
            "-n",
            "0",
        ]
        assert measure.command(project, "burst") == [
            *upstream,
            "-p",
            "no:xdist",
            "-p",
            "no:xdist.looponfail",
        ]


def test_no_implicit_fetch_and_no_host_fallback(monkeypatch, tmp_path):
    monkeypatch.setattr(
        subprocess, "run", lambda *a, **kw: pytest.fail("unexpected launch")
    )
    monkeypatch.setattr(
        sys, "argv", ["local.py", "run", str(tmp_path), "click", "--wheel", "x.whl"]
    )
    with pytest.raises(SystemExit) as exc:
        local.main()
    assert exc.value.code == 2
    monkeypatch.setattr(local.shutil, "which", lambda name: None)
    sys.argv.append("--fetch")
    with pytest.raises(SystemExit) as exc:
        local.main()
    assert exc.value.code == 2
    for phase in ("fetch", "build", "measure"):
        args = local.sandbox(tmp_path, tmp_path, phase)
        assert "--unshare-all" in args and "--clearenv" in args
        assert ("--share-net" in args) == (phase == "fetch")
        assert ("--bind" in args) == (phase != "measure")


@pytest.mark.skipif(sys.version_info < (3, 11), reason="corpus runner requires 3.11+")
def test_all_sandbox_phases_use_the_recorded_umask(monkeypatch, tmp_path):
    wheel = tmp_path / "fixture.whl"
    wheel.touch()
    results = tmp_path / "results"
    masks = []

    def launch(args, **kwargs):
        assert args[0] == "bwrap"
        masks.append(kwargs["umask"])
        return subprocess.CompletedProcess(args, 0, stdout=b"{}")

    monkeypatch.setattr(subprocess, "run", launch)
    monkeypatch.setattr(local.shutil, "which", lambda name: name)
    monkeypatch.setattr(
        sys,
        "argv",
        ["local.py", "run", str(results), "click", "--fetch", "--wheel", str(wheel)],
    )
    assert local.main() == 0
    campaign = json.loads((results / "campaign.json").read_text())
    assert campaign["sandbox_umask"] == "0022"
    assert masks == [0o022] * 3


def test_placement_modes():
    assert measure.placement(["-n", "auto"], measure.SWITCH + b" (hook)") == "loadfile"
    assert measure.placement(["--dist=loadscope"], b"") == "loadscope"
    assert measure.placement(["--dist", "loadgroup"], b"") == "loadgroup"
    assert measure.placement(["-n", "auto"], b"") is None


def test_skip_only_worker_does_not_execute():
    sessions = {
        "gw0": SimpleNamespace(first=3, events={"a": [("execute", "")]}),
        "gw1": SimpleNamespace(first=2, events={"b": [("setup", "skipped")]}),
    }
    assert measure.executor_calls(sessions, {"gw0": 4, "gw1": None}, 1, 5) == {
        "gw0": {"calls": 1, "first_call_ns": 3}
    }
    with pytest.raises(ValueError, match="first call"):
        measure.executor_calls(sessions, {"gw0": 2, "gw1": None}, 1, 5)


PROJECT = {"command": "pytest -n auto", "revision": "c" * 40}
CAMPAIGN = {"manifest": "a" * 64, "wheel": "b" * 64, "repeats": 3}


def result():
    def row(engine, i=0):
        serial = engine == "serial"
        return {
            "engine": engine,
            "round": i,
            "exit_status": 0,
            "first_setup_ns": 1,
            "exit_ns": 5 if engine == "burst" else 6,
            "calls": 2,
            "plugins": [],
            "mode": "serial" if serial else "parallel",
            "workers": 0 if serial else 2,
            "active_executors": 1 if serial else 2,
            "executors": {
                k: {"calls": 2 if serial else 1, "first_call_ns": 2}
                for k in (["main"] if serial else ["gw0", "gw1"])
            },
            "selection_sha256": "e" * 64,
            "outcomes_sha256": "f" * 64,
            "command": measure.command(PROJECT, engine),
        }

    return {
        "campaign": CAMPAIGN,
        "revision": PROJECT["revision"],
        "selected": 2,
        "collection": {
            "command": measure.command(PROJECT, "serial", True),
            "exit_status": 0,
            "plugins": [],
        },
        "reference": row("serial"),
        "selection_sha256": "e" * 64,
        "outcomes_sha256": "f" * 64,
        "samples": [row(e, i) for i in (1, 2, 3) for e in measure.ENGINES],
    }


def test_full_denominator_including_partial_campaign(tmp_path, capsys):
    (tmp_path / "campaign.json").write_text(json.dumps(CAMPAIGN))
    projects = dict.fromkeys(
        ("fast", "tied", "fallback", "usage", "incomplete", "missing"), PROJECT
    )
    faster = result()
    faster["samples"][-1]["exit_ns"] = 40  # median, not the final round
    tied = result()
    for row in tied["samples"]:
        row["exit_ns"] = 6
    fallback = result()
    fallback["samples"][-1].update(
        mode="fallback",
        fallback="hook",
        workers=0,
        active_executors=1,
        executors={"main": {"calls": 2, "first_call_ns": 2}},
    )
    unsupported = result()
    unsupported.update(error="pytest exit status 4")
    unsupported["samples"][-1]["exit_status"] = 4
    for name, data in zip(projects, [faster, tied, fallback, unsupported]):
        (tmp_path / f"{name}.json").write_text(json.dumps(data))
    (tmp_path / "incomplete.json").write_text("{")
    assert score.show(projects, CAMPAIGN["manifest"], tmp_path) == Counter(
        score.STATUSES
    )
    assert "faster 1/6" in capsys.readouterr().out
    assert "burst" not in score.summarize(PROJECT, CAMPAIGN, fallback)[1]


@pytest.mark.parametrize(
    "change",
    [
        {"mode": "fallback"},
        {"workers": 1},
        {"exit_status": 1},
        {"round": 2},
        {"selection_sha256": "a" * 64},
        {"outcomes_sha256": "b" * 64},
        {"plugins": ["extra"]},
        {"command": ["pytest", "-p", "no:cov"]},
        {"executors": {"gw0": {"calls": 2, "first_call_ns": 2}}},
    ],
)
def test_reject_invalid_or_partial_evidence(change):
    data = result()
    data["samples"][-1].update(change)
    assert score.summarize(PROJECT, CAMPAIGN, data) == ("incomplete", {})


def test_smoke_and_changed_campaign_never_score():
    data = result()
    smoke = {**CAMPAIGN, "repeats": 1}
    data.update(campaign=smoke, samples=data["samples"][:3])
    status, summary = score.summarize(PROJECT, smoke, data)
    assert status == "incomplete" and "burst" in summary
    assert score.summarize(PROJECT, CAMPAIGN, data) == ("incomplete", {})


@pytest.mark.parametrize("status", [1, 4, 5])
def test_failed_collection_is_not_retried_or_reported_as_fallback(
    monkeypatch, tmp_path, status
):
    source = tmp_path / "tests"
    source.mkdir()
    monkeypatch.chdir(source)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(measure.suite, "machine", dict)
    launches = []

    def launch(args, cwd, env, timeout):
        launches.append(args)
        assert "PYTEST_DISABLE_PLUGIN_AUTOLOAD" not in env
        return 1, 2, status, measure.suite.FALLBACK + b"example"

    monkeypatch.setattr(measure.suite.bench, "launch", launch)
    data = measure.measure(PROJECT, 3, 30)
    assert launches == [measure.command(PROJECT, "serial", collect=True)]
    assert data["samples"] == []
    assert data["collection"]["exit_status"] == status
    data.update(campaign=CAMPAIGN, revision=PROJECT["revision"])
    expected = "unsupported" if status == 4 else "incomplete"
    assert score.summarize(PROJECT, CAMPAIGN, data) == (expected, {})


@pytest.mark.parametrize(
    "output",
    [None, b"progress", b"discard" + b"\xff" * 8000],
    ids=["silent", "short", "truncated"],
)
def test_reference_timeout_keeps_only_a_local_log_tail(
    monkeypatch, capsysbinary, output
):
    monkeypatch.setattr(measure.suite, "machine", dict)

    def invoke(project, row, timeout, expected=None):
        if expected is None:
            return Counter({"test_one": 1})
        raise subprocess.TimeoutExpired("pytest", timeout, output=output)

    monkeypatch.setattr(measure, "invoke", invoke)
    data = measure.measure(PROJECT, 3, 30)
    captured = capsysbinary.readouterr()
    assert captured.err == (output or b"")[-8000:]
    assert not captured.out
    assert data["error"] == "reference timed out"
    assert data["reference"] == {"engine": "serial"}
    assert data["samples"] == []
    data.update(campaign=CAMPAIGN, revision=PROJECT["revision"])
    assert score.summarize(PROJECT, CAMPAIGN, data) == ("incomplete", {})


@pytest.mark.parametrize("plugin", [False, True])
def test_installed_engines_on_local_suite(monkeypatch, tmp_path, plugin):
    try:
        metadata.distribution("pytest-burst")
    except metadata.PackageNotFoundError:
        pytest.skip("install the local wheel for engine checks")
    pytest.importorskip("xdist")
    root = tmp_path / "fixture"
    root.mkdir()
    monkeypatch.chdir(root)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    (root / "pytest.ini").write_text("[pytest]\naddopts = -n auto -k keep\n")
    # An actual local pytest11 entry point, only visible from this project.
    if plugin:
        dist = root / "fixture_plugin-1.dist-info"
        dist.mkdir()
        (dist / "METADATA").write_text("Name: fixture-plugin\nVersion: 1\n")
        (dist / "entry_points.txt").write_text(
            "[pytest11]\nfixture_plugin = example_plugin\n"
        )
        (root / "example_plugin.py").write_text("def pytest_configure(config): pass\n")
    for i in range(6):
        (root / f"test_{i}.py").write_text(
            "import time\nimport pytest\n"
            "def test_keep(): time.sleep(0.02)\n"
            "@pytest.mark.skip\ndef test_keep_skip(): pass\n"
            "def test_drop(): assert False\n"
        )
    project = {"command": "python -m pytest"}
    data = measure.measure(project, 1, 30)
    assert "error" not in data, data
    assert data["selected"] == 12
    serial, xdist, burst = data["samples"]
    assert serial["mode"] == "serial"
    assert xdist["mode"] == "parallel"
    assert set(xdist["executors"]) == {"gw0", "gw1"}
    assert burst["mode"] == ("fallback" if plugin else "parallel")
    for row in data["samples"]:
        assert row["calls"] == 6
        assert row["selection_sha256"] == data["selection_sha256"]
        assert row["outcomes_sha256"] == data["outcomes_sha256"]
        assert score.valid_row(row, project, data)
    if plugin:
        assert ["fixture_plugin", "fixture-plugin"] in burst["plugins"]
        assert "fixture_plugin" in burst["fallback"]
        assert set(burst["executors"]) == {"main"}
