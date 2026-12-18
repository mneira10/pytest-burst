"""Profile one two-worker launch on a small generated suite."""

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))
import bench
from suites import SEED, generate


def summarize(profile, executed, expected, full, elapsed):
    """Partition a worker's wall time. A call is nested inside its protocol."""
    previous = profile["session_ns"]
    collection = protocol = calls = gaps = 0
    collected = collections = 0
    setup = profile["first_setup_ns"]
    first_call = None
    current = set()
    nodes = []
    for event in profile["events"]:
        start, end = event["start_ns"], event["end_ns"]
        if not previous <= start <= end <= elapsed:
            raise ValueError("overlapping or out-of-bounds worker intervals")
        gaps += start - previous
        previous = end
        if "collected" in event:
            ids = event["collected"]
            current = set(ids)
            if len(ids) != len(current) or not current <= expected:
                raise ValueError("unexpected collection")
            collection += end - start
            collected += len(ids)
            collections += 1
            continue
        node = event["nodeid"]
        if node not in current:
            raise ValueError(f"protocol outside its collection: {node}")
        nodes.append(node)
        begin, finish = event["call_start_ns"], event["call_end_ns"]
        if not start <= begin <= finish <= end:
            raise ValueError(f"call outside protocol: {node}")
        if first_call is None:
            if setup is None or not start <= setup <= begin:
                raise ValueError("first setup outside first protocol")
            first_call = begin
        calls += finish - begin
        protocol += end - start
    if nodes != executed:
        raise ValueError("protocols disagree with execution trace")
    if full and (collections != 1 or current != expected):
        raise ValueError("expected one full collection per worker")
    return {
        "session_ns": profile["session_ns"],
        "first_setup_ns": setup,
        "first_call_ns": first_call,
        "collections": collections,
        "collected": collected,
        "collection_ns": collection,
        "calls": len(nodes),
        "protocol_ns": protocol,
        "call_ns": calls,
        "gaps_ns": gaps,
        "last_event_ns": previous,
    }


def analyze(state, engine, dist, expected, start, end, status):
    trace, profiles = state / "trace", state / "profiles"
    result = bench.validate(trace, expected, engine, 2, status, start, end)
    if {p.name for p in profiles.iterdir()} != {p.name for p in trace.iterdir()}:
        raise ValueError("missing or extra process profile")
    # Bind each profile to its independently validated execution trace by PID.
    # Keep timestamps relative to launch, as in the archived campaign.
    processes = {}
    for path in trace.iterdir():
        header, *records = path.read_text(encoding="utf-8").splitlines()
        worker = header.split("\t")[1]
        executed = [r.split("\t")[1] for r in records if r.startswith("execute\t")]
        data = json.loads((profiles / path.name).read_bytes())
        data["session_ns"] -= start
        data["first_setup_ns"] = next(
            (int(r.split("\t")[1]) - start for r in records if r.startswith("first\t")),
            None,
        )
        for event in data["events"]:
            for key in event:
                if key.endswith("_ns"):
                    event[key] -= start
        processes[worker] = data, executed

    controller = processes.pop("main")[0]["session_ns"]
    workers = {}
    full = engine == "xdist" or dist == "loadfile"
    for worker, (data, executed) in sorted(processes.items()):
        if data["burst"] != (engine == "burst-pytest"):
            raise ValueError("wrong worker engine")
        if not 0 <= controller <= data["session_ns"] <= result["exit_ns"]:
            raise ValueError("invalid session timestamps")
        workers[worker] = summarize(data, executed, expected, full, result["exit_ns"])

    last = max(row["last_event_ns"] for row in workers.values())
    for row in workers.values():
        row["tail_gap_ns"] = last - row["last_event_ns"]
    return dict(
        result,
        controller_session_ns=controller,
        after_workers_ns=result["exit_ns"] - last,
        summary=workers,
        events={worker: data["events"] for worker, (data, _) in processes.items()},
    )


def run(state, engine, dist, shape):
    suite = state / "suite"
    expected = generate(suite, "skew" if shape == "skew" else "light", 0, SEED)
    if shape == "imports":
        for module in suite.glob("test_*.py"):
            with module.open("a", encoding="utf-8") as stream:
                stream.write("\ntime.sleep(0.01)\n")

    probe = state / "probe"
    trace = state / "trace"
    profiles = state / "profiles"
    for path in (probe, trace, profiles):
        path.mkdir()
    shutil.copyfile(bench.PROBE, probe / "_base_probe.py")
    shutil.copyfile(HERE / "probe.py", probe / bench.PROBE.name)
    env = bench.environment(state, trace, engine, 2)
    env["BURST_TIMELINE"] = str(profiles)
    command = bench.command(engine, False)
    command[command.index("--dist=worksteal")] = f"--dist={dist}"
    start, end, status, output = bench.launch(command, suite, env, timeout=30)
    try:
        row = analyze(state, engine, dist, expected, start, end, status)
    except ValueError as exc:
        raise ValueError(f"{exc}\n{output[-2000:].decode(errors='replace')}") from exc
    return dict(row, engine=engine, command=command, shape=shape, seed=SEED)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("engine", choices=("burst-pytest", "xdist"))
    parser.add_argument("--dist", choices=("loadfile", "worksteal"), default="loadfile")
    parser.add_argument(
        "--shape", choices=("light", "imports", "skew"), default="light"
    )
    parser.add_argument("--output", type=Path, required=True, help="new JSON file")
    args = parser.parse_args()
    try:
        with tempfile.TemporaryDirectory() as tmp:
            result = run(Path(tmp).resolve(), args.engine, args.dist, args.shape)
        with args.output.open("x", encoding="utf-8") as stream:
            json.dump(dict(result, machine=bench.machine()), stream, indent=2)
            stream.write("\n")
        keys = ("controller_session_ns", "summary", "after_workers_ns", "exit_ns")
        print(json.dumps({k: result[k] for k in keys}, indent=2))
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        parser.exit(1, f"timeline aborted: {exc}\n")


if __name__ == "__main__":
    main()
