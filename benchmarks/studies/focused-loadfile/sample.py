"""Compare worker starts on one explicit file with two CPUs visible to Burst."""

import argparse
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import bench
from validation import validate


def sample(state, engine, limited):
    root, probe, trace = state / "project", state / "probe", state / "trace"
    for path in root, probe, trace:
        path.mkdir()
    (root / "pytest.ini").write_text("[pytest]\n")
    (root / "test_one.py").write_text(
        """import pytest
from burst_bench_probe import record_body

@pytest.mark.parametrize("value", range(8))
def test_id(request, value):
    record_body(request.node.nodeid)
    assert value >= 0
"""
    )
    expected = [f"test_one.py::test_id[{i}]" for i in range(8)]
    shutil.copyfile(bench.PROBE, probe / bench.PROBE.name)
    env = bench.environment(state, trace, engine, 2)
    del env["PYTEST_XDIST_AUTO_NUM_WORKERS"]
    del env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"]
    env.update(
        PYTEST_PLUGINS=bench.PROBE.stem,
        PYTEST_ADDOPTS="-p no:xdist -p no:xdist.looponfail",
        BURST_BENCH_STARTS="1",
    )
    args = [bench.command(engine, False)[0], "-n", "auto", "--dist=loadfile"]
    if limited:
        args.append("--burst-auto-files")
    args.append("test_one.py")
    start, end, status, output = bench.launch(args, root, env, 20)
    if status or b"falling back" in output:
        raise ValueError(output[-2000:].decode(errors="replace"))
    workers = 1 if limited else 2
    row = validate(trace, set(expected), engine, workers, status, start, end)
    calls = {}
    for path in trace.iterdir():
        header, *events = path.read_text().splitlines()
        worker = header.split("\t")[1]
        if worker != "main":
            ids = [e.split("\t")[1] for e in events if e.startswith("execute\t")]
            if ids and ids != expected:
                raise ValueError(f"unexpected order or split on {worker}: {ids}")
            calls[worker] = len(ids)
    return {
        "engine": engine,
        "args": args[1:],
        "workers": row["workers"],
        "calls": calls,
        "passed": row["passed"],
        "status": row["exit_status"],
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("engine", choices=("burst", "burst-pytest"))
    engine = parser.parse_args().engine
    cpus = (
        len(os.sched_getaffinity(0))
        if hasattr(os, "sched_getaffinity")
        else os.cpu_count()
    )
    if cpus != 2:
        parser.error("run with exactly two CPUs visible to automatic detection")
    for limited in (False, True):
        with tempfile.TemporaryDirectory() as tmp:
            print(json.dumps(sample(Path(tmp), engine, limited), sort_keys=True))
