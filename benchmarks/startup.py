"""Measure how quickly every local Burst worker reaches its first test call."""

import argparse
import hashlib
import json
import os
import shutil
import statistics
import subprocess
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

import bench
import start_suites
from validation import validate

ROOT = Path(__file__).resolve().parents[1]
BINARY = "burst.exe" if os.name == "nt" else "burst"
DEFAULT_SUITES = ("wide", "tree", "params")
WEIGHTS = {"wide": 40, "tree": 40, "params": 20, "sparse": 40}
ENGINE = "burst-pytest"
NO_BYTECODE = shutil.ignore_patterns("__pycache__", "*.pyc")


def build(destination):
    """Freeze both halves of the current checkout, including local edits."""
    cargo = subprocess.run(
        [
            "cargo",
            "build",
            "--release",
            "--locked",
            "--bin",
            "burst",
            "--message-format=json-render-diagnostics",
        ],
        cwd=ROOT,
        check=True,
        stdout=subprocess.PIPE,
    )
    # A configured build target can leave an older target/release/burst in
    # place. Only benchmark the executable Cargo reports for this invocation.
    messages = (json.loads(line) for line in cargo.stdout.splitlines())
    binaries = [
        m["executable"]
        for m in messages
        if m["reason"] == "compiler-artifact"
        and m["target"]["name"] == "burst"
        and m.get("executable")
    ]
    if len(binaries) != 1:
        raise ValueError("expected one Burst executable from Cargo")
    destination.mkdir()
    shutil.copy2(binaries[0], destination / BINARY)
    shutil.copytree(
        ROOT / "python" / "pytest_burst",
        destination / "pytest_burst",
        ignore=NO_BYTECODE,
    )


def fingerprint(folder):
    """Identify the actual code under test even on a dirty working tree."""
    package = folder / "pytest_burst"
    if not (package / "plugin.py").is_file() or not (package / "__init__.py").is_file():
        raise ValueError(f"missing Burst Python package in {folder}")
    digest = hashlib.sha256()
    # The whole folder is on PYTHONPATH. A top-level sitecustomize.py or
    # an extension module could change what runs even if the package matches.
    binary = folder / BINARY
    others = (p for p in folder.rglob("*") if p != binary and p.is_file())
    for path in [binary, *sorted(others)]:
        digest.update(path.relative_to(folder).as_posix().encode())
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def sample(folder, shape, options):
    with tempfile.TemporaryDirectory() as tmp:
        state = Path(tmp).resolve()
        suite = state / "suite"
        expected = start_suites.generate(suite, shape, options.large)
        trace = state / "trace"
        trace.mkdir()
        (state / "probe").mkdir()
        shutil.copyfile(bench.PROBE, state / "probe" / bench.PROBE.name)
        env = bench.environment(state, trace, ENGINE, options.workers)
        env.update(
            PYTHONPATH=os.pathsep.join([env["PYTHONPATH"], str(folder)]),
            PYTEST_BURST_EXECUTABLE=str(folder / BINARY),
            BURST_BENCH_STARTS="1",
        )
        args = bench.command(ENGINE, False)
        start, end, status, output = bench.launch(args, suite, env, options.timeout)
        try:
            row = validate(
                trace,
                expected,
                ENGINE,
                options.workers,
                status,
                start,
                end,
                require_active=True,
            )
        except ValueError as exc:
            tail = output[-2000:].decode(errors="replace")
            raise ValueError(f"{shape}: {exc}\n{tail}") from exc
        return dict(row, **timings(row))


def timings(row):
    calls = row["worker_call_ns"]
    mean = statistics.mean(calls.values())
    last = max(calls.values())
    return {
        "first_call_ns": min(calls.values()),
        "mean_call_ns": mean,
        "all_call_ns": last,
        "mean_startup_ns": statistics.mean(row["worker_session_ns"].values())
        - row["controller_session_ns"],
        "mean_pickup_ns": statistics.mean(
            call - row["worker_session_ns"][worker] for worker, call in calls.items()
        ),
        "score_ns": (mean + last) / 2,
    }


def rounds(builds, options):
    first = True
    for i in range(options.repeats):
        for j, shape in enumerate(options.suites):
            # Adjacent pairs share the same workload. Alternate who goes first.
            names = list(builds)
            if (i + j) % 2:
                names.reverse()
            for name in names:
                if not first and options.cooldown:
                    time.sleep(options.cooldown)
                first = False
                row = sample(builds[name], shape, options)
                yield dict(row, build=name, shape=shape, round=i + 1)


def summarize(rows, options):
    weights = {shape: WEIGHTS[shape] for shape in options.suites}
    result = {}
    for name in dict.fromkeys(row["build"] for row in rows):
        samples = [row for row in rows if row["build"] == name]
        metrics = {}
        for shape in weights:
            cases = [row for row in samples if row["shape"] == shape]
            metrics[shape] = {
                key: statistics.median(row[key] for row in cases)
                for key in (
                    "controller_session_ns",
                    "mean_startup_ns",
                    "first_setup_ns",
                    "first_call_ns",
                    "mean_call_ns",
                    "all_call_ns",
                    "mean_pickup_ns",
                    "exit_ns",
                    "score_ns",
                )
            }
        scores = [
            sum(
                row["score_ns"] * weights[row["shape"]]
                for row in samples
                if row["round"] == i
            )
            / sum(weights.values())
            for i in range(1, options.repeats + 1)
        ]
        median = statistics.median(scores)
        result[name] = {
            "score_ns": median,
            "mad_ns": statistics.median(abs(x - median) for x in scores),
            "rounds_ns": scores,
            "medians": metrics,
        }
    return result


def paired_change(summary):
    """Compare adjacent trials within the same round to limit clock drift."""
    baseline = summary["baseline"]["rounds_ns"]
    candidate = summary["candidate"]["rounds_ns"]
    deltas = [b - a for a, b in zip(baseline, candidate, strict=True)]
    return {
        "median_delta_ns": statistics.median(deltas),
        "faster_rounds": sum(d < 0 for d in deltas),
        "rounds": len(deltas),
    }


def report(summary, paired):
    columns = {
        "controller": "controller_session_ns",
        "workers": "mean_startup_ns",
        "pickup": "mean_pickup_ns",
        "first": "first_call_ns",
        "mean": "mean_call_ns",
        "all": "all_call_ns",
        "exit": "exit_ns",
    }
    print(f"{'Median ms':17}" + "".join(f"{label:>11}" for label in columns))
    for name, result in summary.items():
        for shape, medians in result["medians"].items():
            values = "".join(f"{medians[key] / 1e6:11.2f}" for key in columns.values())
            print(f"{name:10} {shape:6}{values}")
        print(
            f"{name} score {result['score_ns'] / 1e6:.2f} ms "
            f"(MAD {result['mad_ns'] / 1e6:.2f} ms, lower is better)"
        )
    if paired:
        delta = summary["candidate"]["score_ns"] / summary["baseline"]["score_ns"] - 1
        print(
            f"Candidate vs baseline {delta:+.2%} by score, "
            f"{paired['median_delta_ns'] / 1e6:+.2f} ms median paired change, "
            f"faster in {paired['faster_rounds']}/{paired['rounds']} rounds"
        )


def run(options, work):
    builds = {}
    hashes = {}
    if options.against:
        # Give both builds fresh Python caches and leave the saved build alone.
        builds["baseline"] = work / "baseline"
        shutil.copytree(
            options.against / "build", builds["baseline"], ignore=NO_BYTECODE
        )
        saved = options.against / "results.json"
        try:
            previous = json.loads(saved.read_text(encoding="utf-8"))
            expected = previous["builds"]["candidate"]
        except (KeyError, TypeError, json.JSONDecodeError) as exc:
            raise ValueError(f"missing or invalid build hash in {saved}") from exc
        hashes["baseline"] = fingerprint(builds["baseline"])
        if hashes["baseline"] != expected:
            raise ValueError(f"saved build no longer matches {saved}")
    builds["candidate"] = work / "candidate"
    build(builds["candidate"])
    hashes["candidate"] = fingerprint(builds["candidate"])
    metadata = {
        "started": datetime.now(timezone.utc).isoformat(),
        "measurement": "launch_to_first_test_body",
        "machine": bench.machine(),
        "options": vars(options),
        "weights": {shape: WEIGHTS[shape] for shape in options.suites},
        "builds": hashes,
        "command": bench.command(ENGINE, False),
    }
    rows = list(rounds(builds, options))
    summary = summarize(rows, options)
    paired = paired_change(summary) if options.against else None
    if options.output:
        shutil.copytree(
            builds["candidate"], options.output / "build", ignore=NO_BYTECODE
        )
        bench.write_json(
            options.output / "results.json",
            dict(metadata, samples=rows, summary=summary, paired=paired),
        )
    report(summary, paired)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workers", type=bench.positive, default=4)
    parser.add_argument("--repeats", type=bench.positive, default=3)
    parser.add_argument(
        "--cooldown",
        type=bench.positive,
        default=0,
        metavar="SECONDS",
        help="pause between launches outside the timed interval (default: no pause)",
    )
    parser.add_argument(
        "--suites",
        nargs="+",
        choices=WEIGHTS,
        default=list(DEFAULT_SUITES),
        help="default: wide tree params. Use sparse for a quick large-tree scan.",
    )
    parser.add_argument(
        "--large", action="store_true", help="run the full stress sizes"
    )
    parser.add_argument(
        "--timeout", type=bench.positive, default=600, help="seconds per launch"
    )
    parser.add_argument(
        "--output", type=Path, help="new directory for results and a reusable build"
    )
    parser.add_argument(
        "--against", type=Path, help="rerun a trusted local build from --output"
    )
    options = parser.parse_args()
    if len(set(options.suites)) != len(options.suites):
        parser.error("duplicate suite")
    try:
        if options.output:
            options.output.mkdir(parents=True)
        (ROOT / "target").mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=ROOT / "target") as tmp:
            run(options, Path(tmp).resolve())
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        parser.exit(1, f"startup benchmark aborted: {exc}\n")


if __name__ == "__main__":
    main()
