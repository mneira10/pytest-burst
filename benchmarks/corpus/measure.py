"""Run inside the offline namespace. Never import a project into the host."""

import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from importlib import metadata
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "real_suite"))
import run as suite

ENGINES = ("serial", "xdist", "burst")
LOG_TAIL_BYTES = 8000
SWITCH = (
    b"pytest-burst: switching from --dist=worksteal to --dist=loadfile "
    b"for full collection"
)


def placement(args, output):
    if SWITCH in output:
        return "loadfile"
    for i, arg in enumerate(args):
        if arg == "--dist":
            return args[i + 1]
        if arg.startswith("--dist="):
            return arg.split("=", 1)[1]
    return None


def executor_calls(sessions, stamps, start, end):
    calls = {}
    for name, session in sessions.items():
        count = sum(("execute", "") in events for events in session.events.values())
        stamp = stamps[name]
        if count:
            if (
                session.first is None
                or stamp is None
                or not session.first <= stamp <= end
            ):
                raise ValueError("missing or invalid first call")
            calls[name] = {"calls": count, "first_call_ns": stamp - start}
        elif stamp is not None:
            raise ValueError("spurious first call")
    return calls


def command(project, engine, collect=False):
    args = shlex.split(project["command"])
    if engine == "burst":
        args.extend(["-p", "no:xdist", "-p", "no:xdist.looponfail"])
    else:
        args.extend(["-p", "no:burst"])
    if engine == "serial":
        args.extend(["-n", "0"])  # Last, including after project addopts.
    if collect:
        args.append("--collect-only")
    return args


def invoke(project, row, timeout, expected=None, reference=None):
    engine = row["engine"]
    workers = project.get("workers", 2)
    with tempfile.TemporaryDirectory() as tmp:
        state = Path(tmp)
        trace, probe, plugins = state / "trace", state / "probe", state / "plugins"
        for directory in (trace, probe, plugins):
            directory.mkdir()
        shutil.copyfile(suite.bench.PROBE, probe / "_base_probe.py")
        shutil.copyfile(suite.HERE / "probe.py", probe / suite.bench.PROBE.name)
        env = suite.bench.environment(state, trace, "serial", workers)
        del env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"]
        env.update(
            VIRTUAL_ENV=sys.prefix,
            PYTEST_BURST_HISTORY="0",
            BURST_BENCH_PLUGIN_DIR=str(plugins),
        )
        if project.get("wheelhouse"):
            # Nested build environments start empty. Give both installers
            # the same read-only files for every engine, including collection.
            env.update(
                PIP_NO_INDEX="1",
                PIP_FIND_LINKS="/work/wheelhouse",
                UV_NO_INDEX="1",
                UV_FIND_LINKS="/work/wheelhouse",
                UV_OFFLINE="1",
            )
        # Keep a stable absolute path for parametrized IDs, but start each
        # invocation with a fresh checkout including all project settings.
        cwd = state.parent / "suite"
        shutil.copytree(
            Path.cwd(), cwd, symlinks=True, ignore=shutil.ignore_patterns(".git")
        )
        args = command(project, engine, expected is None)
        row.update(
            command=args,
            load1=os.getloadavg()[0] if hasattr(os, "getloadavg") else None,
        )
        try:
            start, end, status, output = suite.bench.launch(args, cwd, env, timeout)
        finally:
            shutil.rmtree(cwd)
        row.update(exit_status=status, exit_ns=end - start)
        fallback = suite.FALLBACK in output
        if fallback:
            reason = output.split(suite.FALLBACK, 1)[1].split(b"\n", 1)[0]
            row["fallback"] = reason.decode(errors="replace").strip()[:500]
        if status:
            sys.stderr.buffer.write(output[-LOG_TAIL_BYTES:])
            raise ValueError(f"pytest exit status {status}")

        sessions = suite.read_sessions(trace, start, end)
        records = {name: json.loads((plugins / name).read_text()) for name in sessions}
        loaded = records["main"][0]
        if any(names != loaded for names, stamp in records.values()):
            raise ValueError("worker plugins differ from controller")
        row["plugins"] = loaded
        if expected is None:
            return suite.collection(sessions)

        dist = placement(args, output)
        actual, first, active, calls = suite.validate(
            sessions,
            engine,
            workers,
            expected,
            reference,
            fallback,
            grouped=dist == "loadfile",
            full_collection=dist in ("loadgroup", "loadscope"),
        )
        executors = executor_calls(
            sessions, {k: v[1] for k, v in records.items()}, start, end
        )
        row.update(
            automatic_loadfile=SWITCH in output,
            mode="fallback"
            if fallback
            else "serial"
            if engine == "serial"
            else "parallel",
            workers=len(sessions) - 1,
            active_executors=active,
            calls=calls,
            executors=executors,
            first_setup_ns=first - start,
            selection_sha256=suite.digest(Counter(actual.keys())),
            outcomes_sha256=suite.digest(actual),
        )
        return actual


def measure(project, repeats, timeout, cooldown=0):
    result = {
        "machine": suite.machine(),
        "packages": {d.name: d.version for d in metadata.distributions()},
        "collection": {"engine": "serial"},
        "samples": [],
    }
    try:
        stage = "collection"
        expected = invoke(project, result["collection"], timeout)
        result.update(
            selected=expected.total(), selection_sha256=suite.digest(expected)
        )
        stage = "reference"
        if cooldown:
            time.sleep(cooldown)
        result["reference"] = {"engine": "serial"}
        reference = invoke(project, result["reference"], timeout, expected)
        if result["collection"]["plugins"] != result["reference"]["plugins"]:
            raise ValueError("plugins differ from collection")
        result["outcomes_sha256"] = suite.digest(reference)
        for i in range(repeats):
            offset = i % len(ENGINES)
            for engine in ENGINES[offset:] + ENGINES[:offset]:
                stage = f"round {i + 1} {engine}"
                if cooldown:
                    time.sleep(cooldown)
                print(stage, file=sys.stderr, flush=True)
                row = {"engine": engine, "round": i + 1}
                result["samples"].append(row)
                invoke(project, row, timeout, expected, reference)
                if row["plugins"] != result["reference"]["plugins"]:
                    raise ValueError("plugins differ from serial")
    except subprocess.TimeoutExpired as exc:
        if exc.output:
            sys.stderr.buffer.write(exc.output[-LOG_TAIL_BYTES:])
        result["error"] = f"{stage} timed out"
    except (OSError, ValueError) as exc:
        result["error"] = f"{stage}: {exc}"
    return result


if __name__ == "__main__":
    import tomllib

    if HERE != Path("/input/corpus") or Path.cwd() != Path("/work/project"):
        sys.exit("Use local.py run to measure inside Bubblewrap")
    name, repeats, timeout, cooldown = sys.argv[1:]
    manifest = tomllib.loads((HERE / "projects.toml").read_text())
    result = measure(manifest[name], int(repeats), int(timeout), int(cooldown))
    print(json.dumps(result))
