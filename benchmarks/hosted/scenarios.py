"""Fixed Actions workload matrix and paired synthetic comparisons."""

import json
import os
import shutil
import sys
import tempfile
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "corpus"))
import local
import measure

suite = measure.suite
bench = suite.bench
ROUNDS = 7
PILOT = ("click", "attrs", "dateutil", "build")
CASES = {
    "light": measure.ENGINES,
    "skew": measure.ENGINES,
    "repeat": (*measure.ENGINES, "burst-off"),
    "one-file": (*measure.ENGINES, "burst-cap"),
}


def workloads(scope):
    pins = {"synthetic": (), "pilot": PILOT, "all": tuple(local.PROJECTS)}[scope]
    return ["synthetic", *pins]


def generate(case, template):
    if case == "repeat":
        # Same four equal-sized files and unequal costs as the placement study.
        sys.path.insert(0, str(ROOT / "studies" / "loadfile_history"))
        from run_case import project

        reference = project(template)["reference"]
        return sorted(p.name for p in template.glob("test_*.py")), reference[
            "selection_sha256"
        ]

    ids = bench.generate(
        template, "light" if case == "one-file" else case, 0, bench.SEED
    )
    if case == "one-file":
        return ["test_0000.py"], suite.digest(
            Counter(n for n in ids if n.startswith("test_0000.py::"))
        )
    return [], suite.digest(Counter(ids))


def launch(cwd, paths, variant, expected=None, reference=None):
    engine = variant.split("-")[0]
    workers = 1 if variant == "burst-cap" else 2
    dist = "loadfile" if paths else "worksteal"
    args = measure.command(
        {"command": f"pytest -n auto --dist={dist}"}, engine, expected is None
    )
    if variant == "burst-cap":
        args.append("--burst-auto-files")
    args += paths
    with tempfile.TemporaryDirectory() as tmp:
        state = Path(tmp)
        trace, probe, plugins = (state / name for name in ("trace", "probe", "plugins"))
        for directory in (trace, probe, plugins):
            directory.mkdir()
        shutil.copyfile(bench.PROBE, probe / "_base_probe.py")
        shutil.copyfile(suite.HERE / "probe.py", probe / bench.PROBE.name)
        env = bench.environment(state, trace, "serial", workers)
        del env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"]
        if len(paths) == 1 and engine == "burst":
            # Both sides of the cap comparison must use real CPU discovery.
            del env["PYTEST_XDIST_AUTO_NUM_WORKERS"]
        env.update(BURST_BENCH_PLUGIN_DIR=str(plugins), VIRTUAL_ENV=sys.prefix)
        if variant == "burst-off":
            env["PYTEST_BURST_HISTORY"] = "0"
        start, end, status, output = bench.launch(args, cwd, env, 60)
        if status or suite.FALLBACK in output:
            raise ValueError(f"{variant} failed or fell back: {output[-1000:]!r}")
        sessions = suite.read_sessions(trace, start, end)
        stamps = {}
        for name in sessions:
            loaded, stamps[name] = json.loads((plugins / name).read_text())
            if loaded:
                raise ValueError(
                    "unexpected third-party plugins in synthetic environment"
                )
        if expected is None:
            return suite.collection(sessions), {}
        actual, _, _, calls = suite.validate(
            sessions, engine, workers, expected, reference, False, grouped=bool(paths)
        )
        executors = measure.executor_calls(sessions, stamps, start, end)
        if calls != expected.total() or len(executors) != (
            1 if engine == "serial" or len(paths) == 1 else workers
        ):
            raise ValueError("unexpected test or active worker count")
        return actual, {
            "engine": variant,
            "command": args,
            "calls": calls,
            "workers": len(sessions) - 1,
            "executors": executors,
            "exit_ns": end - start,
        }


def sample(case, root, rounds):
    template = root / "template"
    paths, digest = generate(case, template)
    cwd = root / "reference"
    shutil.copytree(template, cwd)
    expected, _ = launch(cwd, paths, "serial")
    if suite.digest(expected) != digest:
        raise ValueError("serial collection differs from generated IDs")
    reference, _ = launch(cwd, paths, "serial", expected)
    result = {
        "selection_sha256": digest,
        "outcomes_sha256": suite.digest(reference),
        "selected": expected.total(),
        "primes": [],
        "samples": [],
    }
    variants = CASES[case]
    # For repeat only, prime a separate copy per engine and retain its cache.
    for i in range(0 if case == "repeat" else 1, rounds + 1):
        offset = (i - 1) % len(variants)
        for variant in variants[offset:] + variants[:offset]:
            cwd = root / variant
            if not cwd.exists():
                shutil.copytree(template, cwd)
            _, row = launch(cwd, paths, variant, expected, reference)
            result["samples" if i else "primes"].append(dict(row, round=i))
            if case != "repeat":
                shutil.rmtree(cwd)
    return result


def synthetic(output):
    cpus = sorted(os.sched_getaffinity(0))
    if len(cpus) < 2:
        raise ValueError("need two CPUs")
    os.sched_setaffinity(0, cpus[:2])
    data = {"machine": suite.machine(), "cases": {}, "wheel": os.environ["DIGEST"]}
    for case in CASES:
        print(case, flush=True)
        with tempfile.TemporaryDirectory() as tmp:
            data["cases"][case] = sample(case, Path(tmp), ROUNDS)
    bench.write_json(output, data)


if __name__ == "__main__":
    action, value = sys.argv[1:]
    if action == "matrix":
        print(json.dumps(workloads(value)))
    elif action == "run":
        synthetic(Path(value))
    else:
        sys.exit("expected matrix SCOPE or run OUTPUT")
