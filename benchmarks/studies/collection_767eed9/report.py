"""Check the saved worksteal runs and print the README table."""

import hashlib
import json
from pathlib import Path
from statistics import median

ENGINES = ("xdist", "burst-pytest", "burst")
HOSTS = {"Linux": "Linux", "macOS": "Darwin", "Windows": "Windows"}


def digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def timings(host):
    path = Path(__file__).with_name(f"{host.lower()}.jsonl")
    metadata, *records = map(json.loads, path.read_text(encoding="utf-8").splitlines())
    if (
        metadata["machine"]["os"] != HOSTS[host]
        or metadata["commit"] != "da7fd90a1419b5a4df761b5c0acd0eff8d7a84f9"
        or metadata["run_id"] != "49982624853"
    ):
        raise ValueError(f"unexpected source for {host}")
    rows = iter(records)
    for files in (100, 1000):
        ids = {
            f"test_mod_{i:04}.py::test_value[{case}]": 1
            for i in range(files)
            for case in range(10_000 // files)
        }
        phases = [(phase, "passed") for phase in ("setup", "call", "teardown")]
        samples = {engine: [] for engine in ENGINES}
        for round_id in range(4):
            offset = round_id - 1
            order = ENGINES[offset:] + ENGINES[:offset] if round_id else ("serial",)
            for engine in order:
                row = next(rows, {})
                required = {
                    "engine": engine,
                    "files": files,
                    "round": round_id,
                    "mode": "parallel" if round_id else "serial",
                    "workers": 2 if round_id else 0,
                    "active_executors": 2 if round_id else 1,
                    "calls": len(ids),
                    "exit_status": 0,
                }
                if not round_id:
                    required["selection_sha256"] = digest(ids)
                    required["outcomes_sha256"] = digest(dict.fromkeys(ids, phases))
                if any(row.get(k) != v for k, v in required.items()) or not (
                    0 < row["first_setup_ns"] < row["exit_ns"]
                ):
                    raise ValueError(
                        f"invalid {host} {files} {engine} round {round_id}"
                    )
                if round_id:
                    samples[engine].append(row["exit_ns"])
        yield files, [median(samples[engine]) / 1e9 for engine in ENGINES]
    if list(rows):
        raise ValueError(f"extra rows for {host}")


if __name__ == "__main__":
    print("| Host | Files | pytest-xdist | Burst via pytest | Native `burst` |")
    print("| --- | ---: | ---: | ---: | ---: |")
    for host in HOSTS:
        for files, seconds in timings(host):
            cells = " | ".join(f"{s:.2f} s" for s in seconds)
            print(f"| {host} | {files:,} | {cells} |")
