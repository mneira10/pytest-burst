"""Observe one parallel invocation inside an offline, disposable namespace."""

import json
import shutil
import sys
from collections import Counter, defaultdict
from itertools import groupby
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "corpus"))
import measure

suite = measure.suite


def ordered(*times):
    if not all(type(t) is int for t in times) or list(times) != sorted(times):
        raise ValueError("missing, overlapping or out-of-bounds intervals")


def summarize(data, session, first_call, start, end, files, remaining):
    """Reconcile worker intervals with the independently validated probe."""
    if data.get("invalid"):
        raise ValueError("unsupported collection or call sequence")
    begin, collected = data["collection_start"], data["collection_end"]
    ordered(start, data["session_ns"], begin, collected, end)
    events = data["protocols"]
    nodes = list(session.events)
    if not nodes or [e["node"] for e in events] != nodes:
        raise ValueError("protocols disagree with worker trace")
    ordered(events[0]["start"], session.first, events[0]["end"])
    if remaining is not None and [e["following"] for e in events] != nodes[1:] + [None]:
        raise ValueError("wrong placement lookahead")

    previous = collected
    segments = []
    calls = 0
    for key, group in groupby(events, lambda e: files[e["node"]]):
        chunk = list(group)
        if remaining is not None and remaining.pop(key, None) != [
            e["node"] for e in chunk
        ]:
            raise ValueError("split or reordered placement unit")
        segment = {
            "file": key,
            "start_ns": chunk[0]["start"] - start,
            "end_ns": chunk[-1]["end"] - start,
            "items": len(chunk),
            "calls": 0,
            "protocol_ns": 0,
            "call_ns": 0,
        }
        for event in chunk:
            left, right = event["start"], event["end"]
            ordered(previous, left, right, end)
            previous = right
            segment["protocol_ns"] += right - left
            if ("execute", "") in session.events[event["node"]]:
                a, b = event.get("call_start"), event.get("call_end")
                ordered(left, a, b, right)
                if not calls:
                    ordered(session.first, a, first_call, b)
                segment["call_ns"] += b - a
                segment["calls"] += 1
                calls += 1
            elif "call_start" in event or "call_end" in event:
                raise ValueError("call observed after skipped setup")
        segments.append(segment)

    protocol = sum(s["protocol_ns"] for s in segments)
    return {
        "items": len(nodes),
        "calls": calls,
        "session_ns": data["session_ns"] - start,
        "collection_start_ns": begin - start,
        "collection_ns": collected - begin,
        "first_protocol_ns": events[0]["start"] - start,
        "first_call_ns": first_call - start if calls else None,
        "last_protocol_ns": previous - start,
        "protocol_ns": protocol,
        "call_ns": sum(s["call_ns"] for s in segments),
        "gaps_ns": previous - data["session_ns"] - (collected - begin) - protocol,
        "segments": segments,
    }


def analyze(state, request, start, end, status, output):
    if status or suite.FALLBACK in output:
        raise ValueError("failed or fallback execution")
    trace = state / "trace"
    sessions = suite.read_sessions(trace, start, end)
    if set(sessions) != {p.name for p in (state / "plugins").iterdir()}:
        raise ValueError("missing or extra plugin records")
    profiles = state / "profiles"
    if {p.name for p in profiles.iterdir()} != {p.name for p in trace.iterdir()}:
        raise ValueError("missing or extra profiles")
    data = {}
    for path in trace.iterdir():
        with path.open(encoding="utf-8") as stream:
            worker = stream.readline().split("\t")[1]
        profile = json.loads((profiles / path.name).read_bytes())
        if profile["worker"] != worker:
            raise ValueError("worker profile identity mismatch")
        data[worker] = profile

    baseline = request["reference"]
    stamps = {}
    for name in sessions:
        plugins, stamps[name] = json.loads((state / "plugins" / name).read_bytes())
        if plugins != baseline["plugins"]:
            raise ValueError("plugins differ from serial")
    executors = measure.executor_calls(sessions, stamps, start, end)
    engine = request["engine"]
    burst = engine == "burst"
    controller = data.pop("main")
    switched = measure.SWITCH in output
    if not burst and switched:
        raise ValueError("unexpected loadfile switch")
    if burst and (
        controller["dist"] != "loadfile"
        or switched != (controller["requested"] != "loadfile")
    ):
        raise ValueError("expected Burst loadfile")

    # An archived digest permits a single launch without rerunning serial.
    expected = Counter(sessions["gw0"].selected)
    if (
        expected.total() != request["selected"]
        or len(expected) != expected.total()
        or suite.digest(expected) != baseline["selection_sha256"]
    ):
        raise ValueError("selection differs from serial")
    actual, _, _, calls = suite.validate(
        sessions, engine, request["workers"], expected, None, False, grouped=burst
    )
    if (
        calls != baseline["calls"]
        or suite.digest(actual) != baseline["outcomes_sha256"]
    ):
        raise ValueError("outcomes differ from serial")

    manifest = data["gw0"]["manifest"]
    paths, files = {}, {}
    units = defaultdict(list)
    for node, path in manifest:
        if not isinstance(path, str) or not path:
            raise ValueError("invalid file key")
        key = paths.setdefault(path, len(paths))
        files[node] = key
        units[key].append(node)
    rows = {}
    for worker, profile in sorted(data.items()):
        ordered(start, controller["session_ns"], profile["session_ns"], end)
        if (
            profile["manifest"] != manifest
            or [node for node, _ in manifest] != sessions[worker].selected
        ):
            raise ValueError("worker manifest mismatch")
        rows[worker] = summarize(
            profile,
            sessions[worker],
            stamps[worker],
            start,
            end,
            files,
            units if burst else None,
        )
    if burst and units:
        raise ValueError("unexecuted placement units")
    last = max(row["last_protocol_ns"] for row in rows.values())
    for row in rows.values():
        row["tail_gap_ns"] = last - row["last_protocol_ns"]
    first = min(value["first_call_ns"] for value in executors.values())
    result = {
        "diagnostic": "placement_tail",
        "engine": engine,
        "dist": controller["dist"],
        "automatic_loadfile": switched,
        "files": len(paths),
        "selected": len(expected),
        "calls": calls,
        "first_call_ns": first,
        "after_first_call_ns": end - start - first,
        "after_workers_ns": end - start - last,
        "exit_ns": end - start,
        "workers": rows,
    }
    if request["paths"]:
        result["paths"] = list(paths)
    return result


def observe(state, source, request):
    trace, probe, plugins = state / "trace", state / "probe", state / "plugins"
    for directory in (trace, probe, plugins, state / "profiles"):
        directory.mkdir()
    shutil.copyfile(suite.bench.PROBE, probe / "_base_probe.py")
    shutil.copyfile(suite.HERE / "probe.py", probe / "_real_probe.py")
    shutil.copyfile(HERE / "probe.py", probe / suite.bench.PROBE.name)
    env = suite.bench.environment(state, trace, "serial", request["workers"])
    del env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"]
    env.update(
        VIRTUAL_ENV=sys.prefix,
        PYTEST_BURST_HISTORY="0",
        BURST_BENCH_PLUGIN_DIR=str(plugins),
    )
    cwd = state / "suite"
    shutil.copytree(source, cwd, symlinks=True, ignore=shutil.ignore_patterns(".git"))
    run = suite.bench.launch(request["command"], cwd, env, request["timeout"])
    return analyze(state, request, *run)


if __name__ == "__main__":
    if HERE != Path("/input/studies/placement_tail") or Path.cwd() != Path(
        "/work/project"
    ):
        sys.exit("Run diagnose.py to enter the offline namespace")
    request = json.loads(Path("/input/request.json").read_bytes())
    print(json.dumps(observe(Path("/tmp"), Path.cwd(), request)))
