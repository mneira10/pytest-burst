"""Profile one fresh two-worker launch with normal pytest11 discovery."""

import argparse
import json
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "startup_costs"))
from sample import SWITCH, bench, project, validate


def measure(state, engine, shape):
    suite, probe, trace = state / "suite", state / "probe", state / "trace"
    expected, targets = project(suite, shape)
    imports = state / "imports"
    for directory in (probe, trace, imports):
        directory.mkdir()
    shutil.copyfile(bench.PROBE, probe / bench.PROBE.name)
    shutil.copyfile(Path(__file__).with_name("observe.py"), probe / "sitecustomize.py")
    env = bench.environment(state, trace, engine, 2)
    del env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"]
    env.update(
        PYTEST_PLUGINS=bench.PROBE.stem,
        PYTEST_ADDOPTS="-p no:xdist -p no:xdist.looponfail",
        BURST_BENCH_STARTS="1",
        IMPORT_TRACE=str(imports),
    )
    start, end, status, output = bench.launch(
        bench.command(engine, False) + targets, suite, env, 15
    )
    if (
        status
        or b"falling back" in output
        or output.count(SWITCH) != int(shape == "mixed")
    ):
        raise ValueError(output[-2000:].decode(errors="replace"))
    row = validate(trace, expected, engine, 2, status, start, end, require_active=True)
    processes = {}
    for path in trace.iterdir():
        role = path.read_text().splitlines()[0].split()[1]
        record = json.loads((imports / path.name).read_text())
        if not {"pytest_burst.plugin", "pytest"} <= record["cpu_ns"].keys():
            raise ValueError(f"missing startup imports for {role}")
        processes[role] = record
    return {"passed": row["worker_passed"], "processes": processes}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("build")
    parser.add_argument("engine", choices=("burst", "burst-pytest"))
    parser.add_argument("shape", choices=("tiny", "mixed"))
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        data = measure(Path(tmp), args.engine, args.shape)
        print(json.dumps(dict(vars(args), **data), sort_keys=True))
