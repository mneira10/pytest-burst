"""Compare exact worker assignments on a generated, repeated loadfile selection."""

import argparse
import json
import shutil
import sys
import tempfile
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "placement_tail"))
import observe

# File costs split into two equal calls. Keep the gaps large enough
# to distinguish the workers even with modest dispatch and reporting noise.
COSTS_MS = [480, 120, 300, 20]
COLD = {"gw0": [0, 2], "gw1": [1, 3]}
WARM = {"gw0": [2, 1], "gw1": [0, 3]}


def project(cwd):
    cwd.mkdir()
    (cwd / "pytest.ini").write_text("[pytest]\n")
    paths, expected = [], {}
    for index, cost in enumerate(COSTS_MS):
        name = f"test_{index}.py"
        paths.append(name)
        (cwd / name).write_text(
            "import time\nimport pytest\n\n"
            '@pytest.mark.parametrize("i", [0, 1])\n'
            "def test_case(i):\n"
            f"    time.sleep({cost / 2000})\n"
        )
        for i in range(2):
            expected[f"{name}::test_case[{i}]"] = [
                (phase, "passed") for phase in ("setup", "call", "teardown")
            ]
    config = {"command": "python -m pytest -n auto --dist=loadfile"}
    return {
        "engine": "burst",
        "command": observe.measure.command(config, "burst") + paths,
        "workers": 2,
        "selected": len(expected),
        "paths": False,
        "reference": {
            "plugins": [],
            "calls": len(expected),
            "selection_sha256": observe.suite.digest(Counter(expected.keys())),
            "outcomes_sha256": observe.suite.digest(expected),
        },
    }


def run(state, cwd, request, expected):
    # Keep the suite and its cache between launches. Use fresh probes, logs
    # and empty home directories for each independent process tree.
    trace, probe, plugins = state / "trace", state / "probe", state / "plugins"
    for directory in (trace, probe, plugins, state / "profiles"):
        directory.mkdir(parents=True)
    suite = observe.suite
    shutil.copyfile(suite.bench.PROBE, probe / "_base_probe.py")
    shutil.copyfile(suite.HERE / "probe.py", probe / "_real_probe.py")
    shutil.copyfile(observe.HERE / "probe.py", probe / suite.bench.PROBE.name)
    env = suite.bench.environment(state, trace, "serial", request["workers"])
    del env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"]
    env.update(VIRTUAL_ENV=sys.prefix, BURST_BENCH_PLUGIN_DIR=str(plugins))
    launch = suite.bench.launch(request["command"], cwd, env, 30)
    result = observe.analyze(state, request, *launch)
    workers = result["workers"]
    actual = {
        name: [s["file"] for s in worker["segments"]]
        for name, worker in workers.items()
    }
    if actual != expected or any(w["calls"] != 4 for w in workers.values()):
        raise ValueError(f"unexpected assignments: {actual}")
    start = min(w["first_protocol_ns"] for w in workers.values())
    end = max(w["last_protocol_ns"] for w in workers.values())
    return {
        "assignments": actual,
        "model_ms": max(sum(COSTS_MS[i] for i in files) for files in actual.values()),
        "protocol_span_ms": round((end - start) / 1e6, 1),
        "wall_ms": round(result["exit_ns"] / 1e6, 1),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", action="store_true", help="expect no learning")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        cwd = root / "suite"
        request = project(cwd)
        print(json.dumps(request["reference"]))
        for i, assignment in enumerate((COLD, COLD if args.baseline else WARM)):
            row = run(root / str(i), cwd, request, assignment)
            print(json.dumps(row), flush=True)


if __name__ == "__main__":
    main()
