"""Reconcile per-process execution traces with pytest's serial selection."""

import json
from collections import Counter, defaultdict
from dataclasses import dataclass


@dataclass
class Session:
    workers: int
    collected: int
    burst_worker: bool
    selected: list[str]
    first: int | None
    events: dict[str, list[tuple[str, str]]]


def read_sessions(directory, start, end):
    sessions = {}
    for path in directory.iterdir():
        with path.open(encoding="utf-8") as stream:
            label, worker, count = stream.readline().rstrip("\n").split("\t")
            if label != "session" or worker in sessions:
                raise ValueError("unexpected or duplicate session")
            events = defaultdict(list)
            first = None
            for line in stream:
                phase, rest = line.rstrip("\n").split("\t", 1)
                if phase == "finish":
                    collected, burst_worker, selected = json.loads(rest)
                    if stream.read(1):
                        raise ValueError("extra session data")
                    break
                if phase == "first":
                    stamp, node = rest.split("\t")
                    if first is not None or events or not start <= int(stamp) <= end:
                        raise ValueError("invalid setup timestamp")
                    first = int(stamp)
                    first_node = node
                    continue
                if phase == "execute":
                    outcome, node = "", rest
                elif phase == "deferred_setup":
                    outcome, node = rest.split("\t")
                    if outcome != "passed" or events.get(node) != [("execute", "")]:
                        raise ValueError("invalid deferred setup")
                    events[node].insert(0, ("setup", outcome))
                    continue
                elif phase in ("setup", "subtest", "call", "teardown"):
                    outcome, node = rest.split("\t")
                else:
                    raise ValueError("unexpected trace event")
                if (
                    first is not None
                    and not events
                    and (node != first_node or phase not in ("setup", "execute"))
                ):
                    raise ValueError("first setup disagrees with reports")
                events[node].append((phase, outcome))
            else:
                raise ValueError("unfinished session")
            sessions[worker] = Session(
                int(count), collected, burst_worker, selected, first, dict(events)
            )
    if (
        "main" not in sessions
        or sessions["main"].workers
        or sessions["main"].burst_worker
    ):
        raise ValueError("missing or invalid controller")
    return sessions


def collection(sessions):
    main = sessions["main"]
    if len(sessions) != 1 or main.events or main.first is not None:
        raise ValueError("unexpected execution during collection")
    nodes = main.selected
    if not nodes or main.collected != len(nodes):
        raise ValueError("empty or incomplete serial collection")
    if len(nodes) != len(set(nodes)):
        raise ValueError("ambiguous duplicate node IDs in serial selection")
    return Counter(nodes)


def reports(events):
    """Require a real call between successful setup and its call report."""
    if not events or events[-1] != ("teardown", "passed"):
        raise ValueError("missing or unsuccessful teardown")
    if events[0] in (("setup", "skipped"), ("setup", "xskipped")):
        if len(events) != 2:
            raise ValueError("execution after skipped setup")
        return events
    outcomes = ("passed", "skipped", "xskipped", "xpassed")
    if (
        len(events) < 4
        or events[:2] != [("setup", "passed"), ("execute", "")]
        or events[-2][0] != "call"
        or events[-2][1] not in outcomes
        or any(
            phase != "subtest" or outcome not in outcomes
            for phase, outcome in events[2:-2]
        )
    ):
        raise ValueError("missing, duplicate or invalid execution")
    return [events[0], *events[2:]]


def validate(
    sessions,
    engine,
    workers,
    expected,
    reference,
    fallback,
    *,
    grouped=False,
    full_collection=False,
):
    burst = engine.startswith("burst")
    parallel = engine != "serial" and not fallback
    if fallback and not burst:
        raise ValueError("unexpected fallback")
    required = {f"gw{i}" for i in range(workers)} if parallel else set()
    if set(sessions) != required | {"main"}:
        raise ValueError("missing or unexpected workers")
    main = sessions["main"]
    if main.collected != expected.total():
        raise ValueError("controller collection count differs from serial")
    if parallel and (main.first is not None or main.selected):
        raise ValueError("unexpected local controller execution")

    starts = []
    actual = {}
    owners = {}
    placement = parallel and burst and grouped
    streaming = parallel and burst and not (grouped or full_collection)
    for name in required or {"main"}:
        session = sessions[name]
        if session.workers != (workers if parallel else 0) or session.burst_worker != (
            parallel and burst
        ):
            raise ValueError("wrong worker count or engine")
        if session.collected != len(session.selected):
            raise ValueError("incomplete selection")
        # Streaming Burst must run its entire local selection. Placement
        # and xdist must collect the whole selection even on idle workers.
        selected = Counter(session.selected)
        if selected != (Counter(session.events.keys()) if streaming else expected):
            raise ValueError("selection differs from expected items")
        if bool(session.events) != (session.first is not None):
            raise ValueError("missing or spurious setup timestamp")
        if session.first is not None:
            starts.append(session.first)
        for node, events in session.events.items():
            if node in actual:
                raise ValueError("duplicate execution across workers")
            if placement:
                path = node.partition("::")[0]
                if owners.setdefault(path, name) != name:
                    raise ValueError("grouped file executed on multiple workers")
            actual[node] = reports(events)

    if Counter(actual.keys()) != expected:
        raise ValueError("executions differ from serial selection")
    if parallel and main.events != actual:
        raise ValueError("controller reports differ from workers")
    if reference is not None and actual != reference:
        raise ValueError("outcomes differ from serial")
    calls = sum(phases[-2][0] == "call" for phases in actual.values())
    if not calls:
        raise ValueError("no test calls")
    return actual, min(starts), len(starts), calls
