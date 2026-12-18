"""Check pauses and campaign settings without sleeping or launching projects."""

import json
import subprocess
import sys
from collections import Counter
from types import SimpleNamespace

import local
import measure
import pytest


@pytest.mark.parametrize(
    "cooldown, failure",
    [(0, None), (7, None), (7, "collection"), (7, "reference"), (7, "xdist")],
)
def test_pause_only_between_invocations(monkeypatch, cooldown, failure):
    events = []

    def invoke(project, row, timeout, expected=None, reference=None):
        assert timeout == 13
        stage = row["engine"]
        if reference is None:
            stage = "collection" if expected is None else "reference"
        events.append(stage)
        if stage == failure:
            raise subprocess.TimeoutExpired("pytest", timeout)
        row["plugins"] = []
        return Counter({"test_one": 1})

    monkeypatch.setattr(measure.suite, "machine", dict)
    monkeypatch.setattr(measure, "time", SimpleNamespace(sleep=events.append))
    monkeypatch.setattr(measure, "invoke", invoke)
    result = measure.measure({}, repeats=2, timeout=13, cooldown=cooldown)

    expected = ["collection", "reference"]
    expected += ["serial", "xdist", "burst", "xdist", "burst", "serial"]
    if failure:
        assert result["error"].endswith("timed out")
        expected = expected[: expected.index(failure) + 1]
    else:
        assert "error" not in result
    if cooldown:
        assert events[1::2] == [cooldown] * (len(expected) - 1)
        events = events[::2]
    assert events == expected


@pytest.fixture
def runner(monkeypatch, tmp_path):
    if sys.version_info < (3, 11):
        pytest.skip("corpus runner requires 3.11+")
    wheel = tmp_path / "fixture.whl"
    wheel.touch()
    zone = tmp_path / "zone"
    zone.write_bytes(b"TZif fixture")
    monkeypatch.setattr(local, "ZONE_FILE", zone)
    monkeypatch.setattr(local, "restore_ignored_signals", lambda: None)
    phases = []

    def launch(argv, **kwargs):
        phases.append((argv, kwargs["timeout"]))
        return subprocess.CompletedProcess(argv, 0, stdout=b"{}")

    monkeypatch.setattr(subprocess, "run", launch)
    monkeypatch.setattr(local.shutil, "which", lambda name: name)

    def run_project(name, *args):
        argv = [
            "local.py",
            "run",
            str(tmp_path),
            name,
            "--fetch",
            "--wheel",
            str(wheel),
        ]
        monkeypatch.setattr(sys, "argv", [*argv, *args])
        return local.main()

    return run_project, phases


@pytest.mark.parametrize("value", ["-1", "0.5"])
def test_reject_invalid_cooldown(runner, value, capsys):
    run, phases = runner
    with pytest.raises(SystemExit) as exc:
        run("click", "--cooldown", value)
    assert exc.value.code == 2
    assert "cooldown" in capsys.readouterr().err
    assert not phases


@pytest.mark.parametrize(
    "args, seconds", [([], 0), (["--cooldown", "0"], 0), (["--cooldown", "7"], 7)]
)
def test_campaign_and_namespace_timeout(runner, tmp_path, capsys, args, seconds):
    run, phases = runner
    options = ["--repeats", "2", "--timeout", "13"]
    assert run("click", *options, *args) == 0
    campaign = json.loads((tmp_path / "campaign.json").read_text())
    assert campaign["cooldown"] == seconds
    assert json.loads((tmp_path / "click.json").read_text())["campaign"] == campaign
    assert phases[-1][0][-4:] == ["click", "2", "13", str(seconds)]
    assert [limit for _, limit in phases] == [600, 600, 8 * (13 + 30) + 7 * seconds]

    with pytest.raises(SystemExit) as exc:
        run("attrs", *options, "--cooldown", "1")
    assert exc.value.code == 2
    assert "different campaign settings" in capsys.readouterr().err
    assert len(phases) == 3
