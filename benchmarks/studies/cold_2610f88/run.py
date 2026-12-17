"""Run the cold study on Linux with the generated benchmark harness."""

import argparse
import hashlib
import json
import os
import sys
import sysconfig
import tempfile
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import bench
from suites import EXTRA, FOCUS, SEED, generate

ENGINES = ("serial", "xdist", "burst-pytest", "burst")
# Shape, selection, unrelated items, samples per engine.
CASES = [
    ("light", "full", EXTRA, 1),
    ("light", "full", 0, 30),
    ("light", "focused", 0, 30),
    ("light", "focused", EXTRA, 30),
    ("skew", "full", 0, 30),
    ("skew", "focused", 0, 30),
    ("skew", "focused", EXTRA, 30),
    ("large-file", "full", 0, 5),
    ("large-file", "focused", 0, 30),
    ("large-file", "focused", EXTRA, 30),
    ("skew", "full", EXTRA, 1),
    ("large-file", "full", EXTRA, 1),
]
# Repeat complete light and skew groups under lower load, without pooling
# them with the original observations or repeating the expanded full pilots.
SMALL = [case for case in CASES if case[0] in ("light", "skew") and case[3] == 30]


def check_wheel(wheel):
    """Match installed code to the archive whose checksum we record."""
    with zipfile.ZipFile(wheel) as archive:
        (binary,) = (
            name for name in archive.namelist() if name.endswith("/scripts/burst")
        )
        files = {binary: Path(sysconfig.get_path("scripts")) / "burst"}
        files.update(
            {
                name: Path(sysconfig.get_path("purelib")) / name
                for name in archive.namelist()
                if name.startswith("pytest_burst/") and name.endswith(".py")
            }
        )
        for name, installed in files.items():
            if installed.read_bytes() != archive.read(name):
                raise ValueError(f"installed {name} differs from wheel")


def cpu_seconds():
    # Aggregate busy ticks across the host, excluding idle, iowait and guest
    # fields (already counted in user/nice). Also track our process tree.
    fields = Path("/proc/stat").read_text().splitlines()[0].split()[1:9]
    busy = sum(int(fields[i]) for i in (0, 1, 2, 5, 6, 7))
    return time.monotonic(), busy / os.sysconf("SC_CLK_TCK"), sum(os.times()[:4])


def trials(repeats):
    yield 0, "reference"
    for i in range(repeats):
        offset = i % len(ENGINES)
        for engine in ENGINES[offset:] + ENGINES[:offset]:
            yield i + 1, engine


def case(options, shape, scope, extra, repeats):
    with tempfile.TemporaryDirectory() as tmp:
        template = Path(tmp) / "template"
        expected = generate(template, shape, extra, SEED)
        focused = scope == "focused"
        if focused:
            expected = {FOCUS}
        digest = hashlib.sha256("\n".join(sorted(expected)).encode()).hexdigest()
        for iteration, engine in trials(repeats):
            load = os.getloadavg()[0]
            start, busy, ours = cpu_seconds()
            # A fresh cold series of length one. This checks every trace
            # against the generator before we keep any timing.
            (row,) = bench.series(options, template, expected, engine, focused)
            end, busy_end, ours_end = cpu_seconds()
            row["command"][0] = Path(row["command"][0]).name
            row.update(
                suite=shape,
                scope=scope,
                extra_tests=extra,
                iteration=iteration,
                node_ids_sha256=digest,
                load1=load,
                other_cpus=round(
                    ((busy_end - busy) - (ours_end - ours)) / (end - start), 2
                ),
            )
            yield row


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("wheel", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument(
        "--repeat-small",
        action="store_true",
        help="only the light and skew 30-round groups",
    )
    args = parser.parse_args()
    check_wheel(args.wheel)
    options = SimpleNamespace(
        state="cold", workers=2, repeats=1, timeout=600, output=args.output
    )
    machine = bench.machine()
    del machine["executable"]
    meta = {
        "started": datetime.now(timezone.utc).isoformat(),
        "machine": machine,
        "wheel": args.wheel.name,
        "sha256": hashlib.sha256(args.wheel.read_bytes()).hexdigest(),
        "seed": SEED,
        "workers": options.workers,
        "timeout": options.timeout,
        "plugins": {e: [bench.PROBE.stem, *bench.PLUGINS[e]] for e in ENGINES},
    }
    args.output.mkdir(parents=True)
    bench.write_json(args.output / "metadata.json", meta)
    cases = SMALL if args.repeat_small else CASES
    with (args.output / "raw.jsonl").open("w", encoding="utf-8") as raw:
        for params in cases:
            print(*params, flush=True)
            for row in case(options, *params):
                print(json.dumps(row, separators=(",", ":")), file=raw, flush=True)
                print(
                    row["iteration"],
                    row["engine"],
                    row["passed"],
                    row["first_setup_ns"],
                    row["exit_ns"],
                    row["other_cpus"],
                    flush=True,
                )


if __name__ == "__main__":
    main()
