"""Validate one fresh Burst launch and optionally profile the Python processes."""

import argparse
import hashlib
import json
import pstats
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import bench
import start_suites
import startup
from validation import validate

PROFILE = """\
import atexit, cProfile, os
profiler = cProfile.Profile()
destination = os.path.join(os.environ["PROFILE"], str(os.getpid()))
atexit.register(profiler.dump_stats, destination)
profiler.enable()
"""
SWITCH = b"switching from --dist=worksteal to --dist=loadfile"


def project(root, shape):
    if shape in ("wide", "sparse", "params"):
        return start_suites.generate(root, shape, False), []
    if shape == "nodes":
        nodes = start_suites.generate(root, "params", False)
        selected = {n for n in nodes if int(n.split("[")[1][:-1]) % 4 == 0}
        args = sorted(selected)
    else:
        root.mkdir()
        (root / "pytest.ini").write_text("[pytest]\n")
        selected = set()
        for i in range(6):
            path = f"test_{i}.py"
            tests = ["test_x"]
            if shape == "mixed":
                if i == 0:
                    tests.extend(["test_y", "test_z"])
                if i == 5:
                    path = "tree/sub/test_5.py"
                    (root / path).parent.mkdir(parents=True)
            source = ""
            for test in tests:
                node = f"{path}::{test}"
                selected.add(node)
                source += (
                    f'def {test}():\n    record_body("{node}")\n'
                    "    import time\n    time.sleep(0.005)\n"
                )
            start_suites._test_module(root / path, source)
        if shape == "tiny":
            return selected, []
        args = [
            "test_0.py::test_y",
            "test_1.py::test_x",
            "./test_0.py::test_x",
            "test_2.py",
            "test_0.py::test_z",
            "test_3.py",
            "tree",
            "test_4.py",
        ]
    (root / "conftest.py").write_text(
        "def pytest_collection_modifyitems(items):\n    items.reverse()\n"
    )
    return selected, args


def counts(path):
    # Count direct calls only. In particular, pytest also evaluates paths
    # independently of Burst's preflight and directory report planning.
    result = {}
    stats = pstats.Stats(str(path))
    for (_, _, name), (_, total, _, _, callers) in stats.stats.items():
        if name in ("_find_and_load", "perform_collect", "_directory_entries"):
            result[name] = total
        for (_, _, caller), calls in callers.items():
            if (caller, name) in {
                ("_target_reason", "abspath"),
                ("_target_reason", "_selector_parts"),
                ("_placement_reports", "is_file"),
                ("_placement_reports", "parents"),
            }:
                result[name] = calls[0]
    return result


def sample(state, engine, shape, profile):
    root, probe, trace = state / "suite", state / "probe", state / "trace"
    expected, targets = project(root, shape)
    probe.mkdir()
    trace.mkdir()
    shutil.copyfile(bench.PROBE, probe / bench.PROBE.name)
    env = bench.environment(state, trace, engine, 2)
    # Use installed pytest11 discovery as in the acceptance tests.
    del env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"]
    env.update(
        PYTEST_PLUGINS=bench.PROBE.stem,
        PYTEST_ADDOPTS="-p no:xdist -p no:xdist.looponfail",
        BURST_BENCH_STARTS="1",
    )
    if profile:
        (probe / "sitecustomize.py").write_text(PROFILE)
        (state / "profiles").mkdir()
        env["PROFILE"] = str(state / "profiles")
    command = bench.command(engine, False) + targets
    start, end, status, output = bench.launch(command, root, env, 15)
    if (
        status
        or b"falling back" in output
        or output.count(SWITCH) != int(shape in ("nodes", "mixed"))
    ):
        raise ValueError(output[-2000:].decode(errors="replace"))
    row = validate(trace, expected, engine, 2, status, start, end, require_active=True)
    if profile:
        return {
            f.read_text().splitlines()[0].split()[1]: counts(state / "profiles" / f.name)
            for f in trace.iterdir()
        }
    times = startup.timings(row)
    return {
        "ids": hashlib.sha256("\n".join(sorted(expected)).encode()).hexdigest(),
        "passed": row["worker_passed"],
        "controller_ns": row["controller_session_ns"],
        "sessions_ns": row["worker_session_ns"],
        "first_ns": times["first_call_ns"],
        "both_ns": times["all_call_ns"],
        "exit_ns": row["exit_ns"],
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("build")
    parser.add_argument("engine", choices=("burst", "burst-pytest"))
    parser.add_argument(
        "shape", choices=("tiny", "wide", "sparse", "params", "nodes", "mixed")
    )
    parser.add_argument("--profile", action="store_true")
    options = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        data = sample(Path(tmp), options.engine, options.shape, options.profile)
        print(json.dumps(dict(vars(options), **data)))
