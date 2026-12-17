"""Compare worksteal runners at fixed test count with fresh projects per launch."""

import argparse
import hashlib
import json
import os
import platform
import statistics
import sys
import tempfile
from collections import Counter
from contextlib import chdir
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "real_suite"))
import run as harness

ENGINES = ("xdist", "burst-pytest", "burst")
TESTS = 10_000
WORKERS = 2


def invoke(files, engine, kind, expected=None, reference=None):
    # All generation and validation happens outside the launch-to-exit timer.
    options = SimpleNamespace(
        workers=WORKERS, timeout=300, nested_pytest=False, selectors=[]
    )
    with tempfile.TemporaryDirectory() as tmp, chdir(tmp):
        Path("pytest.ini").write_text("[pytest]\n", encoding="utf-8")
        source = (
            "import pytest\n"
            f"@pytest.mark.parametrize('case', range({TESTS // files}))\n"
            "def test_value(case): assert int(str(case)) == case\n"
        )
        for i in range(files):
            Path(f"test_mod_{i:04}.py").write_text(source, encoding="utf-8")
        return harness.invoke(options, engine, kind, expected, reference)


def compare(files):
    expected = invoke(files, "serial", "collect")
    generated = Counter(
        f"test_mod_{i:04}.py::test_value[{j}]"
        for i in range(files)
        for j in range(TESTS // files)
    )
    if expected != generated or expected.total() != TESTS:
        raise ValueError("serial collection differs from generated IDs")
    reference, row = invoke(files, "serial", "reference", expected)
    if row["calls"] != TESTS:
        raise ValueError("incomplete serial execution")
    yield dict(
        row,
        files=files,
        round=0,
        selection_sha256=harness.digest(expected),
        outcomes_sha256=harness.digest(reference),
    )
    # Each engine runs first, second and last exactly once.
    for offset in range(len(ENGINES)):
        for engine in ENGINES[offset:] + ENGINES[:offset]:
            _, row = invoke(files, engine, "sample", expected, reference)
            if row["active_executors"] != WORKERS or row["mode"] != "parallel":
                raise ValueError(f"{engine} did not run on both workers")
            yield dict(row, files=files, round=offset + 1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("wheel", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    metadata = {
        "started": datetime.now(timezone.utc).isoformat(),
        "platform": platform.platform(),
        "machine": harness.machine(),
        "wheel": args.wheel.name,
        "wheel_sha256": hashlib.sha256(args.wheel.read_bytes()).hexdigest(),
        "commit": os.environ.get("BENCHMARK_COMMIT"),
        "run_id": os.environ.get("GITHUB_RUN_ID"),
        "run_attempt": os.environ.get("GITHUB_RUN_ATTEMPT"),
    }
    with args.output.open("x", encoding="utf-8") as output:
        print(json.dumps(metadata), file=output, flush=True)
        for files in (100, 1000):
            timings = {engine: [] for engine in ENGINES}
            for row in compare(files):
                print(json.dumps(row), file=output, flush=True)
                print(files, row["round"], row["engine"], row["exit_ns"], flush=True)
                if row["round"]:
                    timings[row["engine"]].append(row["exit_ns"])
            for engine, samples in timings.items():
                print(files, engine, "median", statistics.median(samples) / 1e9, "s")


if __name__ == "__main__":
    main()
