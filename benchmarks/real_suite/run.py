"""Check and time the same existing pytest selection under four launchers."""

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
from importlib import metadata
from pathlib import Path

from checks import collection, read_sessions, validate

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import bench

ENGINES = ("serial", "xdist", "burst-pytest", "burst")
FALLBACK = b"pytest-burst: falling back to regular pytest:"


def digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def machine():
    binary = Path(bench.command("burst", False)[0]).resolve()
    dist = metadata.distribution("pytest-burst")
    source = json.loads(dist.read_text("direct_url.json") or "{}")
    if source.get("dir_info", {}).get("editable") or not any(
        f.locate().resolve() == binary for f in dist.files or ()
    ):
        raise ValueError("install the Burst wheel in the benchmark environment")
    return {
        "os": platform.system(),
        "arch": platform.machine(),
        "logical_cpus": os.cpu_count(),
        "affinity": sorted(os.sched_getaffinity(0))
        if hasattr(os, "sched_getaffinity")
        else None,
        "python": platform.python_version(),
        "packages": {
            name: metadata.version(name)
            for name in ("pytest", "pytest-xdist", "pytest-burst")
        },
    }


def grouped_selectors(targets):
    """Predict full-file placement from the request, independently of traces."""
    first = {}
    for target in targets:
        path, _, selector = target.partition("::")
        if selector:
            key = os.path.normcase(os.path.abspath(path))
            if first.setdefault(key, selector) != selector:
                return True
    return False


def invoke(options, engine, kind, expected=None, reference=None):
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        trace = root / "trace"
        trace.mkdir()
        probe = root / "probe"
        probe.mkdir()
        shutil.copyfile(bench.PROBE, probe / "_base_probe.py")
        shutil.copyfile(HERE / "probe.py", probe / bench.PROBE.name)
        env = bench.environment(root, trace, engine, options.workers)
        env["VIRTUAL_ENV"] = sys.prefix
        if options.nested_pytest:
            env["BURST_BENCH_NESTED"] = "1"
        args = bench.command(engine, False)
        args.extend(["-o", f"cache_dir={root / 'cache'}"])
        if kind == "collect":
            args.append("--collect-only")
        args.extend(options.selectors)
        load = round(os.getloadavg()[0], 2) if hasattr(os, "getloadavg") else None
        start, end, status, output = bench.launch(
            args, Path.cwd(), env, options.timeout
        )
        if status:
            raise ValueError(f"pytest exit status {status}")
        sessions = read_sessions(trace, start, end)
        if kind == "collect":
            return collection(sessions)

        fallback = FALLBACK in output
        actual, first, active, calls = validate(
            sessions,
            engine,
            options.workers,
            expected,
            reference,
            fallback,
            grouped=grouped_selectors(options.targets),
        )
        mode = "serial" if engine == "serial" else "parallel"
        return actual, {
            "engine": engine,
            "mode": "fallback" if fallback else mode,
            "workers": len(sessions) - 1,
            "active_executors": active,
            "calls": calls,
            "exit_status": status,
            "first_setup_ns": first - start,
            "exit_ns": end - start,
            "load1": load,
        }


def summarize(samples, options):
    summary = {}
    reasons = []
    if options.contention != "idle":
        reasons.append("shared or unknown machine load")
    if options.repeats < 30:
        reasons.append("fewer than 30 samples per engine")
    for engine in ENGINES:
        rows = [r for r in samples if r["engine"] == engine]
        fallbacks = sum(r["mode"] == "fallback" for r in rows)
        stats = {"samples": len(rows), "fallbacks": fallbacks}
        if fallbacks:
            reasons.append(f"{engine} fell back to serial")
        elif len(rows) == options.repeats:
            for key in ("first_setup_ns", "exit_ns"):
                stats[key] = bench.stats(r[key] for r in rows)
        else:
            reasons.append(f"incomplete {engine} samples")
        summary[engine] = stats
    return {
        "status": "inconclusive" if reasons else "validated",
        "reasons": reasons,
        "engines": summary,
    }


def run(options, result):
    result.update(
        machine=machine(),
        workers=options.workers,
        timeout_s=options.timeout,
        repeats=options.repeats,
        contention=options.contention,
        nested_pytest=options.nested_pytest,
        selectors_sha256=digest(options.selectors),
    )
    print("serial collection", file=sys.stderr, flush=True)
    expected = invoke(options, "serial", "collect")
    print("serial reference", file=sys.stderr, flush=True)
    reference, row = invoke(options, "serial", "reference", expected)
    result.update(
        selected=expected.total(),
        selection_sha256=digest(expected),
        outcomes_sha256=digest(reference),
        reference=row,
        samples=[],
    )
    for i in range(options.repeats):
        offset = i % len(ENGINES)
        for engine in ENGINES[offset:] + ENGINES[:offset]:
            print(f"round {i + 1} {engine}", file=sys.stderr, flush=True)
            _, row = invoke(options, engine, "sample", expected, reference)
            result["samples"].append(row)
            if row["mode"] == "fallback":
                print(f"{engine} fell back to serial", file=sys.stderr)
    result["summary"] = summarize(result["samples"], options)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--output", type=Path, required=True, help="new JSON file")
    parser.add_argument("--workers", type=bench.positive, default=2)
    parser.add_argument("--repeats", type=bench.positive, default=4)
    parser.add_argument(
        "--timeout", type=bench.positive, default=90, help="seconds per invocation"
    )
    parser.add_argument(
        "--contention", choices=("shared", "idle", "unknown"), default="unknown"
    )
    parser.add_argument(
        "--nested-pytest",
        action="store_true",
        help="clear outer worker identity in executors",
    )
    parser.add_argument("-k")
    parser.add_argument("-m")
    parser.add_argument("targets", nargs="*", help="pytest paths or node IDs")
    options = parser.parse_args()
    if any(arg.startswith(("-", "@")) for arg in options.targets):
        parser.error("only paths and node IDs are supported as targets")
    options.selectors = options.targets.copy()
    for name in ("k", "m"):
        value = getattr(options, name)
        if value:
            options.selectors.extend(["-" + name, value])
    options.output.parent.mkdir(parents=True, exist_ok=True)
    if options.output.exists():
        parser.error("choose a new output file")
    result = {}
    failure = None
    with options.output.open("x", encoding="utf-8") as stream:
        try:
            run(options, result)
        except subprocess.TimeoutExpired:
            reason = failure = "invocation timed out"
        except (OSError, metadata.PackageNotFoundError):
            reason = failure = "check benchmark installation and filesystem access"
        except ValueError as exc:
            # A malformed trace could put arbitrary test data in the exception.
            reason = "validation failed"
            failure = str(exc)
        if failure is not None:
            result["summary"] = {
                "status": "inconclusive",
                "reasons": [reason],
            }
        json.dump(result, stream, indent=2)
        stream.write("\n")
    if failure is not None:
        parser.exit(1, f"inconclusive: {failure}\n")
    print(json.dumps(result["summary"], indent=2))


if __name__ == "__main__":
    main()
