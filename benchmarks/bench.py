"""Time local pytest runs after checking them against a serial reference."""

import argparse
import hashlib
import json
import math
import os
import platform
import shutil
import signal
import statistics
import subprocess
import sys
import sysconfig
import tempfile
import time
from datetime import datetime, timezone
from importlib import metadata
from itertools import product
from pathlib import Path

from suites import EXTRA, FOCUS, SEED, SHAPES, generate
from validation import validate

PROBE = Path(__file__).resolve().parent / "probe" / "burst_bench_probe.py"
PLUGINS = {
    "serial": [],
    "xdist": ["xdist.plugin"],
    "burst-pytest": ["pytest_burst.plugin"],
    "burst": [],
}


def command(engine: str, focused: bool) -> list[str]:
    program = "burst" if engine == "burst" else "pytest"
    executable = shutil.which(program, path=sysconfig.get_path("scripts"))
    if not executable:
        raise ValueError(f"missing {program} in the benchmark environment")
    args = [executable]
    if engine != "serial":
        args.extend(["-n", "auto", "--dist=worksteal"])
    if focused:
        args.append(FOCUS)
    return args


def environment(state: Path, trace: Path, engine: str, workers: int) -> dict:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("PYTEST_", "BURST_", "PYTHON", "XDG_"))
    }
    for var in (
        "HOME",
        "USERPROFILE",
        "XDG_CACHE_HOME",
        "XDG_STATE_HOME",
        "XDG_CONFIG_HOME",
        "LOCALAPPDATA",
        "APPDATA",
        "TMPDIR",
        "TMP",
        "TEMP",
    ):
        location = state / var.lower()
        location.mkdir(exist_ok=True)
        env[var] = str(location)
    env.update(
        PATH=sysconfig.get_path("scripts") + os.pathsep + env.get("PATH", ""),
        PYTHONNOUSERSITE="1",
        PYTHONHASHSEED="0",
        PYTHONPATH=str(state / "probe"),
        PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
        PYTEST_PLUGINS=",".join([PROBE.stem, *PLUGINS[engine]]),
        PYTEST_XDIST_AUTO_NUM_WORKERS=str(workers),
        BURST_BENCH_TRACE=str(trace),
    )
    return env


def launch(args, cwd, env, timeout):
    start = time.monotonic_ns()
    process = subprocess.Popen(
        args,
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=os.name == "posix",
    )
    try:
        output, _ = process.communicate(timeout=timeout)
        end = time.monotonic_ns()
    except BaseException:
        if os.name == "posix":
            try:
                # Burst owns a separate process group for its coordinator.
                # Let pytest cancel it and reap workers before forcing exit.
                os.killpg(process.pid, signal.SIGINT)
                process.communicate(timeout=6)
            except ProcessLookupError:
                pass
            except (KeyboardInterrupt, subprocess.TimeoutExpired):
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        else:
            process.kill()
        process.wait()
        raise
    return start, end, process.returncode, output


def series(options, template, expected, engine, focused):
    reference = engine == "reference"
    if reference:
        engine = "serial"
    warm = options.state == "warm" and not reference
    args = command(engine, focused)
    repeats = 1 if reference else options.repeats
    with tempfile.TemporaryDirectory() as tmp:
        for i in range(0 if warm else 1, repeats + 1):
            kind = "reference" if reference else ("prime" if i == 0 else "sample")
            state = Path(tmp) / ("warm" if warm else str(i))
            if not state.exists():
                shutil.copytree(template, state / "suite")
                (state / "probe").mkdir()
                shutil.copyfile(PROBE, state / "probe" / PROBE.name)
            trace = Path(tmp) / f"trace-{i}"
            trace.mkdir()
            env = environment(state, trace, engine, options.workers)
            start, end, status, output = launch(
                args, state / "suite", env, options.timeout
            )
            try:
                result = validate(
                    trace, expected, engine, options.workers, status, start, end
                )
            except ValueError as exc:
                (options.output / "failed.log").write_bytes(output)
                raise ValueError(
                    f"{engine} {kind} {i}: {exc} (see failed.log)"
                ) from exc
            shutil.rmtree(trace)
            if not warm:
                shutil.rmtree(state)
            yield dict(
                result,
                kind=kind,
                iteration=i,
                engine=engine,
                command=args,
                state="warm" if warm else "cold",
            )


def stats(values):
    ordered = sorted(values)
    return {
        "median": statistics.median(ordered),
        "p95": ordered[math.ceil(0.95 * len(ordered)) - 1],
    }


def summarize(rows):
    groups = {}
    for row in rows:
        if row["kind"] == "sample":
            key = (row["suite"], row["scope"], row["engine"], row["state"])
            groups.setdefault(key, {}).setdefault(row["extra_tests"], []).append(row)
    summary = []
    for (suite, scope, engine, state), by_size in groups.items():
        base, expanded = sorted(by_size)
        metrics = {
            size: {
                key: stats(r[key] for r in samples)
                for key in ("first_setup_ns", "exit_ns")
            }
            for size, samples in by_size.items()
        }
        delta = {
            stat: metrics[expanded]["first_setup_ns"][stat]
            - metrics[base]["first_setup_ns"][stat]
            for stat in ("median", "p95")
        }
        summary.append(
            {
                "suite": suite,
                "scope": scope,
                "engine": engine,
                "state": state,
                "repetitions": len(by_size[base]),
                "by_extra_tests": metrics,
                "first_setup_delta_ns": delta,
            }
        )
    return summary


def machine():
    cpu = platform.processor()
    cpuinfo = Path("/proc/cpuinfo")
    if cpuinfo.is_file():
        cpu = next(
            (
                s.partition(":")[2].strip()
                for s in cpuinfo.read_text().splitlines()
                if s.startswith("model name")
            ),
            cpu,
        )
    return {
        "os": platform.platform(),
        "machine": platform.machine(),
        "cpu": cpu,
        "logical_cpus": os.cpu_count(),
        "affinity": sorted(os.sched_getaffinity(0))
        if hasattr(os, "sched_getaffinity")
        else None,
        "python": sys.version,
        "executable": sys.executable,
        "packages": {d.name: d.version for d in metadata.distributions()},
    }


def write_json(path, data):
    path.write_text(json.dumps(data, indent=2, default=str) + "\n", encoding="utf-8")


def cases(options):
    for shape, extra in product(options.suites, (0, options.extra_tests)):
        with tempfile.TemporaryDirectory() as tmp:
            template = Path(tmp) / "template"
            ids = generate(template, shape, extra, options.seed)
            for scope in ("full", "focused"):
                focused = scope == "focused"
                expected = {FOCUS} if focused else ids
                digest = hashlib.sha256(
                    "\n".join(sorted(expected)).encode()
                ).hexdigest()
                for engine in ["reference", *options.engines]:
                    print(shape, extra, scope, engine, flush=True)
                    for trial in series(options, template, expected, engine, focused):
                        yield dict(
                            trial,
                            suite=shape,
                            scope=scope,
                            extra_tests=extra,
                            node_ids_sha256=digest,
                        )


def run(options):
    options.output.mkdir(parents=True)
    write_json(
        options.output / "metadata.json",
        {
            "started": datetime.now(timezone.utc).isoformat(),
            "machine": machine(),
            "options": vars(options),
            "plugins": {
                e: [PROBE.stem, *PLUGINS[e]] for e in ["serial", *options.engines]
            },
        },
    )
    rows = []
    with (options.output / "raw.jsonl").open("w", encoding="utf-8") as raw:
        for row in cases(options):
            raw.write(json.dumps(row) + "\n")
            raw.flush()
            rows.append(row)
    write_json(options.output / "summary.json", summarize(rows))


def positive(value):
    count = int(value)
    if count <= 0:
        raise argparse.ArgumentTypeError("must be positive")
    return count


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output", type=Path, required=True, help="new result directory"
    )
    parser.add_argument("--suites", nargs="+", choices=SHAPES, default=SHAPES)
    parser.add_argument(
        "--engines", nargs="+", choices=PLUGINS, default=["serial", "xdist"]
    )
    parser.add_argument("--state", choices=("cold", "warm"), default="cold")
    parser.add_argument("--repeats", type=positive, default=30)
    parser.add_argument("--workers", type=positive, default=2)
    parser.add_argument("--extra-tests", type=positive, default=EXTRA)
    parser.add_argument("--seed", type=int, default=SEED)
    parser.add_argument(
        "--timeout", type=positive, default=600, help="seconds per invocation"
    )
    options = parser.parse_args()
    if options.state == "warm" and any(e.startswith("burst") for e in options.engines):
        parser.error("warm Burst requires a verified state and priming protocol")
    try:
        for engine in options.engines:
            command(engine, False)
            if engine.startswith("burst"):
                metadata.version("pytest-burst")
        run(options)
    except (
        OSError,
        ValueError,
        metadata.PackageNotFoundError,
        subprocess.TimeoutExpired,
    ) as exc:
        parser.exit(1, f"benchmark aborted: {exc}\n")


if __name__ == "__main__":
    main()
