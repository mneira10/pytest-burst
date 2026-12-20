"""Check a Linux corpus host offline without fetching or timing any projects."""

import argparse
import hashlib
import os
import platform
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import local

# Use the prepared interpreter without site initialization. Do not import the
# wheel or run its entry points. This also checks for a noexec work directory.
PROBE = """
import os, signal, time, tomllib
from pathlib import Path

assert os.statvfs("/work").f_flag & os.ST_RDONLY, "writable project mount"
assert os.statvfs("/input").f_flag & os.ST_RDONLY, "writable input mount"
launcher = Path("/work/env/bin/burst")
assert launcher.is_file() and os.access(launcher, os.X_OK), "missing or non-executable burst"
assert Path.home() == Path("/tmp/home"), "unexpected home"
assert Path("/etc/localtime").read_bytes().startswith(b"TZif"), "missing tzdata"
assert time.localtime(0).tm_hour == 9, "expected Tokyo local time"
assert signal.getsignal(signal.SIGINT) != signal.SIG_IGN, "SIGINT ignored"
assert signal.getsignal(signal.SIGQUIT) != signal.SIG_IGN, "SIGQUIT ignored"
"""


def probe(wheel):
    with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryFile() as log:
        inputs, work = Path(tmp) / "input", Path(tmp) / "work"
        inputs.mkdir()
        (work / "project").mkdir(parents=True)
        staged = shutil.copyfile(wheel, inputs / wheel.name)

        def check(phase, *command):
            args = local.sandbox(inputs, work, phase) + list(command)
            log.seek(0)
            log.truncate()
            try:
                result = local.launch_sandbox(args, log, 30)
            except subprocess.TimeoutExpired as exc:
                raise RuntimeError(f"{phase} {command[0]} timed out") from exc
            if result.returncode:
                log.seek(0)
                detail = log.read().decode(errors="replace").strip()
                raise RuntimeError(f"{phase} {command[0]} failed: {detail}")
            return result.stdout.decode().strip()

        print(check("build", "git", "--version"))
        print(check("build", "uv", "--version"))
        check(
            "build",
            "uv",
            "venv",
            "--offline",
            "--no-project",
            "--python",
            "/python/bin/python3",
            "/work/env",
        )
        check(
            "build",
            "uv",
            "pip",
            "install",
            "--offline",
            "--no-index",
            "--no-deps",
            "--python",
            "/work/env/bin/python",
            f"/input/{wheel.name}",
        )
        check("measure", "/work/env/bin/python", "-ISc", PROBE)
        if not local.java_available(inputs, work, log):
            print("Warning: fpdf2 needs Java inside the sandbox.", file=sys.stderr)
        print(f"wheel SHA-256: {hashlib.sha256(staged.read_bytes()).hexdigest()}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wheel", required=True, type=Path)
    args = parser.parse_args()
    if sys.platform != "linux" or sys.version_info < (3, 11):
        parser.error("use Linux and Python 3.11+ (3.12.14 for the pinned projects)")
    if not args.wheel.is_file() or args.wheel.suffix != ".whl":
        parser.error("provide one locally built wheel")
    if not shutil.which("bwrap") or not shutil.which("uv"):
        parser.error("install Bubblewrap and uv")
    for path in (
        local.ZONE_FILE,
        "/etc/resolv.conf",
        "/etc/ssl/certs/ca-certificates.crt",
    ):
        if not Path(path).is_file() or not os.access(path, os.R_OK):
            parser.error(f"missing or unreadable sandbox input {path}")

    cpus = len(os.sched_getaffinity(0))
    print(
        f"Python {platform.python_version()}, {platform.machine()}, CPUs allowed: {cpus}"
    )
    if cpus < 4:
        print("Warning: allow four CPUs for the full corpus.", file=sys.stderr)
    if platform.python_version() != "3.12.14":
        print("Warning: saved campaigns used CPython 3.12.14.", file=sys.stderr)
    local.restore_ignored_signals()
    try:
        probe(args.wheel)
    except (OSError, RuntimeError) as exc:
        parser.exit(1, f"Offline host check failed: {exc}\n")
    print(
        f"manifest SHA-256: {hashlib.sha256(local.MANIFEST.read_bytes()).hexdigest()}"
    )
    print("Offline sandbox checks passed. Sustained cooling remains untested.")


if __name__ == "__main__":
    main()
