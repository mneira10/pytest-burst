"""Exercise the offline host check with disposable inputs and fake launches."""

import hashlib
import subprocess
import sys
from pathlib import Path

import check_host
import local
import pytest


@pytest.fixture
def wheel(tmp_path, monkeypatch):
    path = tmp_path / "pytest_burst-0.1.0-py3-none-linux_x86_64.whl"
    path.write_bytes(b"synthetic")
    monkeypatch.setattr(local.shutil, "which", lambda name: f"/usr/bin/{name}")
    return path


def test_probe_uses_only_offline_mounts(wheel, monkeypatch, capsys):
    commands = []
    staged = []

    def launch(args, log, limit):
        assert args[0] == "bwrap"
        assert "--unshare-all" in args and "--share-net" not in args
        assert "--clearenv" in args
        assert ("--bind" in args) == ("git" in args or "uv" in args)
        inputs = Path(args[args.index("/input") - 1])
        assert list(inputs.iterdir()) == [inputs / wheel.name]
        staged.append(inputs)
        commands.append(args)
        return subprocess.CompletedProcess(args, int("java" in args), stdout=b"")

    monkeypatch.setattr(local, "launch_sandbox", launch)
    check_host.probe(wheel)
    assert len(commands) == 6
    assert all(not directory.exists() for directory in staged)
    assert "--offline" in commands[2]
    assert {"--offline", "--no-index", "--no-deps", f"/input/{wheel.name}"} <= set(
        commands[3]
    )
    assert commands[4][-3:-1] == ["/work/env/bin/python", "-ISc"]
    assert commands[5][-2:] == ["java", "-version"]
    out, err = capsys.readouterr()
    assert hashlib.sha256(wheel.read_bytes()).hexdigest() in out
    assert "fpdf2 needs Java" in err


@pytest.mark.parametrize("failure", ["namespace denied", "timed out"])
def test_sandbox_failure_has_no_host_retry(wheel, monkeypatch, failure):
    attempts = []

    def fail(args, log, limit):
        attempts.append(args[0])
        if failure == "timed out":
            raise subprocess.TimeoutExpired(args, limit)
        log.write(failure.encode())
        return subprocess.CompletedProcess(args, 1)

    monkeypatch.setattr(local, "launch_sandbox", fail)
    with pytest.raises(RuntimeError, match=failure):
        check_host.probe(wheel)
    assert attempts == ["bwrap"]


@pytest.mark.skipif(
    sys.platform != "linux" or sys.version_info < (3, 11), reason="Linux runner"
)
def test_missing_timezone_stops_before_launch(wheel, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["check_host.py", "--wheel", str(wheel)])
    monkeypatch.setattr(local, "ZONE_FILE", wheel.parent / "missing")
    monkeypatch.setattr(local, "launch_sandbox", lambda *_: pytest.fail("launched"))
    with pytest.raises(SystemExit, match="2"):
        check_host.main()
    assert "missing or unreadable sandbox input" in capsys.readouterr().err
