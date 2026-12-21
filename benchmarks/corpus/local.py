"""Run pinned projects locally under Linux Bubblewrap. Fetching is opt-in."""

import argparse
import hashlib
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

import score

HERE = Path(__file__).resolve().parent
MANIFEST = HERE / "projects.toml"
PROJECTS = tomllib.loads(MANIFEST.read_text(encoding="utf-8"))
SANDBOX_UMASK = 0o022
TIMEZONE = "Asia/Tokyo"
ZONE_FILE = Path("/usr/share/zoneinfo") / TIMEZONE
# The pinned dateutil job tests system 2024a independently from its much
# newer Python tzdata dependency. Only use verified, precompiled data files.
DATEUTIL_TZDATA = "9068bc196136463f5245e51efda838afa15aaeca9903f49050dfa2679db4d252"
INPUTS = (
    "bench.py",
    "suites.py",
    "validation.py",
    "probe/burst_bench_probe.py",
    "real_suite/run.py",
    "real_suite/probe.py",
    "real_suite/checks.py",
    "corpus/projects.toml",
    "corpus/measure.py",
    "corpus/prepare.py",
)


def restore_ignored_signals():
    # Noninteractive shells can start background jobs with both ignored.
    # SIG_IGN survives exec, even across bwrap and pytest's new session.
    if os.name == "posix":
        if signal.getsignal(signal.SIGINT) == signal.SIG_IGN:
            signal.signal(signal.SIGINT, signal.default_int_handler)
        if signal.getsignal(signal.SIGQUIT) == signal.SIG_IGN:
            signal.signal(signal.SIGQUIT, signal.SIG_DFL)


def dateutil_zones(path):
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != DATEUTIL_TZDATA:
        raise ValueError("expected the pinned tzdata 2024.1 wheel")
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return {
            name.removeprefix("tzdata/zoneinfo/"): archive.read(name)
            for name in archive.namelist()
            if name.startswith("tzdata/zoneinfo/") and not name.endswith(("/", ".py"))
        }


def sandbox(inputs, work, phase):
    # The input tree contains only the wheel and listed harness files. Keep
    # the script, interpreter, uv, and the prepared tree read-only at timing.
    flags = [
        "bwrap",
        "--unshare-all",
        "--die-with-parent",
        "--new-session",
        "--cap-drop",
        "ALL",
        "--clearenv",
        "--ro-bind",
        "/usr",
        "/usr",
        "--symlink",
        ZONE_FILE.as_posix(),
        "/etc/localtime",
        "--symlink",
        "usr/bin",
        "/bin",
        "--ro-bind-try",
        "/lib",
        "/lib",
        "--ro-bind-try",
        "/lib64",
        "/lib64",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--tmpfs",
        "/tmp",
        "--dir",
        "/tmp/home",
        "--ro-bind",
        sys.base_prefix,
        "/python",
        "--ro-bind",
        shutil.which("uv"),
        "/tools/uv",
        "--ro-bind",
        inputs,
        "/input",
        "--ro-bind" if phase == "measure" else "--bind",
        work,
        "/work",
        "--chdir",
        "/work/project",
    ]
    if (inputs / "zoneinfo").is_dir():
        flags.extend(["--ro-bind", inputs / "zoneinfo", "/usr/share/zoneinfo"])
    env = {
        "PATH": "/tools:/usr/bin:/bin",
        "HOME": "/tmp/home",
        "USER": "runner",
        "LANG": "C.UTF-8",
        "UV_NO_CONFIG": "1",
        "UV_PYTHON_DOWNLOADS": "never",
        "UV_LINK_MODE": "copy",
        "UV_CONCURRENT_BUILDS": "1",
        "MAX_CONCURRENCY": "2",
        "GIT_TERMINAL_PROMPT": "0",
    }
    if phase == "fetch":
        flags += [
            "--share-net",
            "--ro-bind",
            "/etc/resolv.conf",
            "/etc/resolv.conf",
            "--ro-bind",
            "/etc/ssl/certs/ca-certificates.crt",
            "/ca.pem",
        ]
        env["GIT_SSL_CAINFO"] = "/ca.pem"
    for key, value in env.items():
        flags.extend(["--setenv", key, value])
    return flags


def launch_sandbox(args, log, limit):
    return subprocess.run(
        args,
        check=False,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=log,
        env={"PATH": os.environ["PATH"]},
        # Keep private host logs independent of project file modes.
        umask=SANDBOX_UMASK,
        timeout=limit,
    )


def java_available(inputs, work, log):
    # A host PATH lookup can follow /etc/alternatives outside the sandbox.
    args = sandbox(inputs, work, "measure") + ["java", "-version"]
    try:
        return launch_sandbox(args, log, 10).returncode == 0
    except subprocess.TimeoutExpired:
        return False


def check_java(inputs, work, log):
    if java_available(inputs, work, log):
        return True
    warning = (
        "fpdf2: java -version failed or timed out in the offline sandbox. "
        "Table extraction tests need a JRE with a working /usr/bin/java "
        "independent of host /etc/alternatives. Continuing with all tests."
    )
    print(warning, file=sys.stderr)
    log.write((warning + "\n").encode())
    log.flush()
    return False


def execute(options, name, log):
    with tempfile.TemporaryDirectory() as tmp:
        inputs, work = Path(tmp) / "input", Path(tmp) / "work"
        (work / "project").mkdir(parents=True)
        for path in INPUTS:
            (inputs / path).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(HERE.parent / path, inputs / path)
        shutil.copy(options.wheel, inputs)
        if name == "dateutil" and options.zones:
            for key, data in options.zones.items():
                path = inputs / "zoneinfo" / key
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
        diagnostics = {}
        if name == "fpdf2":
            diagnostics["java_available"] = check_java(inputs, work, log)
        for phase in ("fetch", "build", "measure"):
            print(name, phase, file=sys.stderr, flush=True)
            args = sandbox(inputs, work, phase)
            if phase == "measure":
                args += [
                    "/work/env/bin/python",
                    "-I",
                    "/input/corpus/measure.py",
                    name,
                    str(options.repeats),
                    str(options.timeout),
                    str(options.cooldown),
                ]
                launches = 2 + 3 * options.repeats
                limit = launches * (options.timeout + 30)
                limit += (launches - 1) * options.cooldown
            else:
                args += [
                    "/python/bin/python3",
                    "-IS",
                    "/input/corpus/prepare.py",
                    phase,
                    name,
                ]
                limit = 600
            try:
                proc = launch_sandbox(args, log, limit)
            except subprocess.TimeoutExpired:
                return {**diagnostics, "error": f"{phase} timed out"}
            if proc.returncode:
                return {**diagnostics, "error": f"{phase} exited {proc.returncode}"}
        result = json.loads(proc.stdout)
        if not isinstance(result, dict):
            return {**diagnostics, "error": "invalid measurement JSON"}
        return {**result, **diagnostics}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("list")
    sub.add_parser("report").add_argument("results", type=Path)
    run = sub.add_parser("run")
    run.add_argument("results", type=Path)
    run.add_argument("names", nargs="+", choices=[*PROJECTS, "all"])
    run.add_argument("--wheel", type=Path, required=True)
    run.add_argument(
        "--dateutil-tzdata",
        type=Path,
        help="tzdata 2024.1 wheel for a dateutil-only run",
    )
    run.add_argument("--fetch", action="store_true", required=True)
    run.add_argument("--repeats", type=int, default=3)
    run.add_argument("--timeout", type=int, default=180)
    run.add_argument(
        "--cooldown",
        type=int,
        default=0,
        metavar="SECONDS",
        help="pause between pytest launches within each project (default: 0)",
    )
    options = parser.parse_args()
    if options.action == "list":
        for name, p in PROJECTS.items():
            url = f"https://github.com/{p['repo']}/blob/{p['revision']}/{p['evidence']}"
            print(f"{name}  {p['command']}\n  {p['note']}\n  {url}")
        return
    results = options.results
    manifest = hashlib.sha256(MANIFEST.read_bytes()).hexdigest()
    failed = False
    if options.action == "run":
        if sys.version_info < (3, 11):
            parser.error("use Python 3.12.14 for the pinned projects")
        if options.repeats < 1 or options.timeout < 1:
            parser.error("repeats and timeout must be positive")
        if options.cooldown < 0:
            parser.error("cooldown must be nonnegative")
        if not shutil.which("bwrap") or not shutil.which("uv"):
            parser.error("install Bubblewrap and uv")
        if not options.wheel.is_file() or options.wheel.suffix != ".whl":
            parser.error("provide one locally built wheel")
        names = list(PROJECTS) if options.names == ["all"] else options.names
        if "all" in names or len(set(names)) != len(names):
            parser.error("choose distinct projects or all")
        restore_ignored_signals()
        options.zones = None
        try:
            if options.dateutil_tzdata:
                if names != ["dateutil"]:
                    parser.error("--dateutil-tzdata requires a dateutil-only run")
                options.zones = dateutil_zones(options.dateutil_tzdata)
            zone = options.zones[TIMEZONE] if options.zones else ZONE_FILE.read_bytes()
            zone_hash = hashlib.sha256(zone).hexdigest()
        except ValueError as exc:
            parser.error(str(exc))
        except OSError:
            parser.error(
                f"check the supplied wheel or install tzdata with a readable {ZONE_FILE}"
            )
        results.mkdir(parents=True, exist_ok=True)
        campaign = {
            "manifest": manifest,
            "wheel": hashlib.sha256(options.wheel.read_bytes()).hexdigest(),
            "cooldown": options.cooldown,
            "repeats": options.repeats,
            "timeout": options.timeout,
            "python": sys.version,
            "sandbox_umask": f"{SANDBOX_UMASK:04o}",
            "sandbox_timezone": TIMEZONE,
            "sandbox_timezone_sha256": zone_hash,
            "restore_ignored_signals": ["SIGINT", "SIGQUIT"],
        }
        if options.zones:
            campaign["dateutil_tzdata_sha256"] = DATEUTIL_TZDATA
        settings = results / "campaign.json"
        if settings.exists() and json.loads(settings.read_text()) != campaign:
            parser.error("choose a fresh directory for different campaign settings")
        if not settings.exists():
            settings.write_text(json.dumps(campaign, indent=2) + "\n")
        for name in names:
            if any(
                (results / f"{name}.{suffix}").exists() for suffix in ("json", "log")
            ):
                parser.error(f"{name} already attempted, use a fresh directory")
        for name in names:
            path = results / f"{name}.json"
            log = path.with_suffix(".log")
            with log.open("xb") as stream:
                try:
                    result = execute(options, name, stream)
                except (OSError, ValueError) as exc:
                    result = {"error": type(exc).__name__}
            result.update(campaign=campaign, revision=PROJECTS[name]["revision"])
            with path.open("x") as out:
                json.dump(result, out, indent=2)
                out.write("\n")
            if "error" in result:
                print(f"{name}: {result['error']!r} (see {log})", file=sys.stderr)
                failed = True
    score.show(PROJECTS, manifest, results)
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
