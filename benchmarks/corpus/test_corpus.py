"""Local fixtures only. No network, upstream checkouts or timing assertions."""

import hashlib
import json
import os
import re
import shlex
import shutil
import signal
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
        index = args.index("/etc/localtime")
        assert args[index - 2 : index] == [
            "--symlink",
            "/usr/share/zoneinfo/Asia/Tokyo",
        ]
        assert args.count("/etc/localtime") == 1 and "/etc" not in args


@pytest.mark.skipif(sys.version_info < (3, 11), reason="corpus runner requires 3.11+")
def test_all_sandbox_phases_use_the_recorded_settings(monkeypatch, tmp_path, capsys):
    wheel = tmp_path / "fixture.whl"
    wheel.touch()
    results = tmp_path / "results"
    masks = []
    zone = tmp_path / "zone"
    zone.write_bytes(b"TZif fixture")
    monkeypatch.setattr(local, "ZONE_FILE", zone)
    restored = []
    monkeypatch.setattr(local, "restore_ignored_signals", lambda: restored.append(1))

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
    assert campaign["sandbox_timezone"] == "Asia/Tokyo"
    assert (
        campaign["sandbox_timezone_sha256"]
        == hashlib.sha256(zone.read_bytes()).hexdigest()
    )
    assert campaign["restore_ignored_signals"] == ["SIGINT", "SIGQUIT"]
    assert restored == [1]
    assert masks == [0o022] * 3
    zone.write_bytes(b"TZif different")
    sys.argv[3] = "attrs"
    with pytest.raises(SystemExit):
        local.main()
    assert "fresh directory" in capsys.readouterr().err
    zone.unlink()
    with pytest.raises(SystemExit):
        local.main()
    assert "install tzdata" in capsys.readouterr().err
    assert masks == [0o022] * 3


@pytest.mark.skipif(os.name != "posix", reason="POSIX signal dispositions")
def test_preserve_custom_signal_handlers(monkeypatch):
    def custom_handler(signum, frame):
        pass

    monkeypatch.setattr(signal, "getsignal", lambda signum: custom_handler)
    monkeypatch.setattr(signal, "signal", lambda *args: pytest.fail("replaced handler"))
    local.restore_ignored_signals()


@pytest.fixture(params=[False, True], ids=["foreground", "background"])
def shell(request):
    if sys.platform != "linux":
        pytest.skip("Linux corpus launcher")
    # Only the disposable Python processes signal themselves. Bash starts
    # with known dispositions even if the outer test runner was backgrounded.
    background = request.param
    script = '"$@" & wait "$!"' if background else 'exec "$@"'
    driver = """
import local, signal, subprocess, sys
for sig in (signal.SIGINT, signal.SIGQUIT):
    assert (signal.getsignal(sig) == signal.SIG_IGN) == (sys.argv[1] == "True")
local.restore_ignored_signals()
assert signal.getsignal(signal.SIGQUIT) == signal.SIG_DFL
try:
    signal.raise_signal(signal.SIGINT)
except KeyboardInterrupt:
    pass
else:
    sys.exit("runner ignored SIGINT")
child = subprocess.run(sys.argv[2:], check=False, start_new_session=True, timeout=10)
sys.exit(child.returncode)
"""

    def launch(child):
        bash = ["env", "--default-signal=INT,QUIT", "bash", "-c", script, "bash"]
        return subprocess.run(
            [*bash, sys.executable, "-c", driver, str(background), *child],
            check=False,
            cwd=local.HERE,
            env={"PATH": os.environ["PATH"]},
            stdin=subprocess.DEVNULL,
            start_new_session=True,
            timeout=15,
            capture_output=True,
        )

    return launch


def test_pytest_handles_interrupt(shell, tmp_path):
    test = tmp_path / "test_interrupt.py"
    test.write_text(
        "import signal\n"
        "def test_interrupt():\n"
        "    assert signal.getsignal(signal.SIGQUIT) == signal.SIG_DFL\n"
        "    signal.raise_signal(signal.SIGINT)\n"
    )
    result = shell(
        [sys.executable, "-Im", "pytest", "--disable-plugin-autoload", "-q", test]
    )
    assert result.returncode == 2, result
    assert b"KeyboardInterrupt" in result.stdout


def test_offline_sandbox_interrupt_and_localtime(shell, tmp_path):
    if not shutil.which("bwrap") or not shutil.which("uv"):
        pytest.skip("requires Bubblewrap and uv")
    inputs, work = tmp_path / "input", tmp_path / "work"
    inputs.mkdir()
    (work / "project").mkdir(parents=True)
    check = """
import os, signal, time
assert "TZ" not in os.environ and time.localtime(0).tm_hour == 9
assert open("/etc/localtime", "rb").read(4) == b"TZif"
assert not os.path.exists("/etc/passwd")
assert signal.getsignal(signal.SIGQUIT) == signal.SIG_DFL
try:
    signal.raise_signal(signal.SIGINT)
except KeyboardInterrupt:
    pass
else:
    raise AssertionError("sandbox ignored SIGINT")
"""
    args = local.sandbox(inputs, work, "measure")
    result = shell([*args, "/python/bin/python3", "-ISc", check])
    if b"bwrap: " in result.stderr and (
        b"namespace" in result.stderr or b"Operation not permitted" in result.stderr
    ):
        pytest.skip(f"Bubblewrap unavailable: {result.stderr!r}")
    assert result.returncode == 0, result


@pytest.mark.parametrize("status", [0, 1, "timeout"])
def test_java_diagnostic_keeps_fpdf2_attempt(monkeypatch, tmp_path, capsys, status):
    wheel = tmp_path / "fixture.whl"
    wheel.touch()
    options = SimpleNamespace(wheel=wheel, repeats=3, timeout=30, cooldown=0)
    phases = []

    def launch(args, log, limit):
        if args[-2:] == ["java", "-version"]:
            assert args[0] == "bwrap" and "--share-net" not in args
            assert "--bind" not in args and "--clearenv" in args
            if status == "timeout":
                raise subprocess.TimeoutExpired(args, limit)
            return subprocess.CompletedProcess(args, status)
        phases.append(args[-2] if args[-1] == "fpdf2" else "measure")
        return subprocess.CompletedProcess(args, 0, stdout=b'{"selected": 42}')

    monkeypatch.setattr(local, "launch_sandbox", launch)
    log = tmp_path / "fpdf2.log"
    with log.open("wb") as stream:
        result = local.execute(options, "fpdf2", stream)
    assert phases == ["fetch", "build", "measure"]
    assert result == {"selected": 42, "java_available": status == 0}
    assert ("JRE" in log.read_text()) == (status != 0)
    assert ("java -version" in capsys.readouterr().err) == (status != 0)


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


def test_dateutil_zoneinfo_is_checked_before_extraction(tmp_path):
    wheel = tmp_path / "tzdata.whl"
    wheel.write_bytes(b"wrong bytes")
    with pytest.raises(ValueError, match="pinned tzdata"):
        local.dateutil_zones(wheel)


@pytest.mark.skipif(sys.version_info < (3, 11), reason="requires runner CLI")
def test_dateutil_private_system_database(tmp_path, monkeypatch):
    import zipfile

    data = tmp_path / "tzdata.whl"
    with zipfile.ZipFile(data, "w") as z:
        z.writestr("tzdata/zoneinfo/Asia/Tokyo", b"TZif")
        z.writestr("tzdata/zoneinfo/__init__.py", b"not data")
        z.writestr("tzdata/__init__.py", b"not data")
    digest = hashlib.sha256(data.read_bytes()).hexdigest()
    monkeypatch.setattr(local, "DATEUTIL_TZDATA", digest)
    monkeypatch.setattr(local, "restore_ignored_signals", lambda: None)
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/" + name)
    mounts = []

    def launch(args, log, limit):
        i = args.index("/usr/share/zoneinfo")
        assert args[i - 2] == "--ro-bind"
        root = args[i - 1]
        assert (root / "Asia/Tokyo").read_bytes() == b"TZif"
        assert not list(root.rglob("*.py"))
        mounts.append(root)
        return subprocess.CompletedProcess(args, 0, b'{"error":"stop"}')

    monkeypatch.setattr(local, "launch_sandbox", launch)
    wheel = tmp_path / "burst.whl"
    wheel.touch()
    results = tmp_path / "results"
    args = [
        "local.py",
        "run",
        str(results),
        "click",
        "--wheel",
        str(wheel),
        "--dateutil-tzdata",
        str(data),
        "--fetch",
    ]
    monkeypatch.setattr(sys, "argv", args)
    with pytest.raises(SystemExit):
        local.main()
    assert not mounts
    args[3] = "dateutil"
    assert local.main() == 1
    assert len(mounts) == 3 and not any(path.exists() for path in mounts)
    campaign = json.loads((results / "campaign.json").read_text())
    assert campaign["dateutil_tzdata_sha256"] == digest
    assert campaign["sandbox_timezone_sha256"] == hashlib.sha256(b"TZif").hexdigest()
