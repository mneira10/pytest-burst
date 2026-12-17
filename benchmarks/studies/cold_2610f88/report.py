"""Check the published rows and rebuild the Markdown tables without running pytest."""

import argparse
import hashlib
import json
import tempfile
from pathlib import Path
from statistics import median

from cold_study import CASES, ENGINES, EXTRA, FOCUS, SEED, SMALL, bench, generate, trials


def checked_samples(rows, cases):
    """Cross-check the schedule and generated identities. Traces are checked live."""
    rows = iter(rows)
    samples = {}
    for shape, scope, extra, repeats in cases:
        with tempfile.TemporaryDirectory() as tmp:
            expected = generate(Path(tmp) / "suite", shape, extra, SEED)
        if scope == "focused":
            expected = {FOCUS}
        digest = hashlib.sha256("\n".join(sorted(expected)).encode()).hexdigest()
        for iteration, runner in trials(repeats):
            engine = "serial" if runner == "reference" else runner
            command = ["burst" if engine == "burst" else "pytest"]
            if engine != "serial":
                command.extend(["-n", "auto", "--dist=worksteal"])
            if scope == "focused":
                command.append(FOCUS)
            required = {
                "suite": shape,
                "scope": scope,
                "extra_tests": extra,
                "engine": engine,
                "iteration": iteration,
                "command": command,
                "kind": "sample" if iteration else "reference",
                "state": "cold",
                "workers": [] if engine == "serial" else ["gw0", "gw1"],
                "node_ids_sha256": digest,
                "exit_status": 0,
                "passed": len(expected),
            }
            row = next(rows, {})
            if (
                any(row.get(k) != v for k, v in required.items())
                or row["first_node"] not in expected
                or not 0 < row["first_setup_ns"] < row["exit_ns"]
            ):
                raise ValueError(
                    f"invalid or missing row for {shape} {scope} +{extra} {runner} #{iteration}"
                )
            if iteration:
                samples.setdefault((shape, scope, extra, engine), []).append(row)
    if list(rows):
        raise ValueError("unexpected trailing rows")
    return samples


def report(rows, cases=CASES):
    samples = checked_samples(rows, cases)
    counts = {(shape, scope, extra): n for shape, scope, extra, n in cases}
    metrics = {
        key: [
            bench.stats(r[field] / 1e6 for r in group)
            for field in ("first_setup_ns", "exit_ns")
        ]
        for key, group in samples.items()
    }
    print("# Cold timings in milliseconds\n")
    print(
        "Each cell shows **first setup / exit**. Counts are per engine and exclude references.\n"
    )
    if cases == CASES:
        print(
            "Expanded full suites have one observation each. The base large-file full"
        )
        print("suite has five. Only 30-run groups get a nearest-rank p95.\n")
    for stat, title in (("median", "Median or single observation"), ("p95", "p95")):
        print(f"## {title}\n")
        print(
            "| Shape | Scope | Added | n | Serial | xdist | pytest + Burst | Native burst |"
        )
        print("| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |")
        for (shape, scope, extra), count in sorted(counts.items()):
            if stat == "p95" and count < 30:
                continue
            cells = []
            for engine in ENGINES:
                values = metrics[shape, scope, extra, engine]
                cells.append(" / ".join(f"{v[stat]:,.1f}" for v in values))
            print(
                f"| {shape} | {scope} | {extra:,} | {count} | "
                + " | ".join(cells)
                + " |"
            )
        print()
    print("## Change in first setup after adding 100,000 tests\n")
    print(
        "Expanded minus base, computed before rounding. Focused rows compare medians."
    )
    if cases == CASES:
        print("Full rows compare a **single expanded run** with the base median.")
    print()
    print("| Shape | Scope | Serial | xdist | pytest + Burst | Native burst |")
    print("| --- | --- | ---: | ---: | ---: | ---: |")
    for shape, scope, extra in sorted(counts):
        if extra or (shape, scope, EXTRA) not in counts:
            continue
        cells = []
        for engine in ENGINES:
            base = metrics[shape, scope, 0, engine][0]["median"]
            expanded = metrics[shape, scope, EXTRA, engine][0]["median"]
            cells.append(f"{expanded - base:+,.1f}")
        print(f"| {shape} | {scope} | " + " | ".join(cells) + " |")

    print("\n## Host load during samples\n")
    print("One-minute load range across runners and median estimated logical CPUs")
    print(
        "busy elsewhere during each runner’s invocations, including copy and validation.\n"
    )
    print(
        "| Shape | Scope | Added | Load range | Serial | xdist | pytest + Burst | Native burst |"
    )
    print("| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |")
    for shape, scope, extra in sorted(counts):
        groups = [samples[shape, scope, extra, engine] for engine in ENGINES]
        loads = [row["load1"] for group in groups for row in group]
        cells = [
            f"{median(row['other_cpus'] for row in group):.2f}" for group in groups
        ]
        print(
            f"| {shape} | {scope} | {extra:,} | {min(loads):.1f}–{max(loads):.1f} | "
            + " | ".join(cells)
            + " |"
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("raw", type=Path)
    parser.add_argument("--repeat-small", action="store_true")
    args = parser.parse_args()
    with args.raw.open(encoding="utf-8") as stream:
        report(map(json.loads, stream), SMALL if args.repeat_small else CASES)
