"""Validate traces outside the launch-to-exit interval."""

from pathlib import Path

REPORTS = ("setup", "call", "teardown")
EXECUTION = ("setup", "execute", "call", "teardown")


def check_events(stream, header, controller, expected, completed, start, end):
    # Controller reports for several items can interleave. Remember only items
    # still in progress here. Share the completed set across worker processes.
    phases = REPORTS if controller else EXECUTION
    pending = {}
    first = None
    starts = []
    for line in stream:
        fields = line.rstrip("\n").split("\t")
        if fields == header:  # Another pytest session in the same process.
            if pending or first:
                raise ValueError("incomplete session")
            first = None
            continue
        if fields[0] == "first":
            _, timestamp, node = fields
            if controller or first is not None or not start <= int(timestamp) <= end:
                raise ValueError("unexpected first setup timestamp")
            first = node
            starts.append((int(timestamp), node))
            continue
        if fields[0] == "execute":
            phase, node = fields
        else:
            phase, outcome, node = fields
            if outcome != "passed":
                raise ValueError(f"{node} {phase} {outcome}")
        if not controller and first is None:
            raise ValueError("missing first setup")
        if first:
            if first != node or phase != "setup":
                raise ValueError("first setup disagrees with reports")
            first = ""  # Matched the first setup of this session.
        if node not in expected or node in completed:
            raise ValueError(f"unexpected or duplicate node {node}")
        index = pending.get(node, 0)
        if phase != phases[index]:
            raise ValueError(f"{node}: expected {phases[index]}, got {phase}")
        if index + 1 == len(phases):
            del pending[node]
            completed.add(node)
        else:
            pending[node] = index + 1
    if pending or first:
        raise ValueError("incomplete session")
    return starts


def validate(
    directory: Path,
    expected: set[str],
    engine: str,
    workers: int,
    status: int,
    start: int,
    end: int,
) -> dict:
    if status != 0:
        raise ValueError(f"exit status {status}, expected 0")

    parallel = engine != "serial"
    required = {f"gw{i}" for i in range(workers)} if parallel else {"main"}
    executed = set()
    reported = set()
    observed = set()
    starts = []
    for path in directory.iterdir():
        with path.open(encoding="utf-8") as stream:
            header = stream.readline().rstrip().split("\t")
            if len(header) != 3 or header[0] != "session":
                raise ValueError(f"missing session header in {path.name}")
            _, worker, count = header
            if worker in observed or worker not in required | {"main"}:
                raise ValueError(f"unexpected or duplicate worker {worker}")
            if int(count) != (0 if worker == "main" else workers):
                raise ValueError(f"wrong worker count from {worker}: {count}")
            observed.add(worker)
            controller = parallel and worker == "main"
            completed = reported if controller else executed
            starts.extend(
                check_events(
                    stream, header, controller, expected, completed, start, end
                )
            )

    if not required <= observed:
        raise ValueError(f"missing workers: {sorted(required - observed)}")
    if executed != expected or not starts:
        raise ValueError(f"expected {len(expected)} executions, saw {len(executed)}")
    # A native command may have no Python controller. Check forwarded reports
    # independently whenever there is one, including the pytest entry point.
    if parallel and (engine != "burst" or "main" in observed) and reported != expected:
        raise ValueError(
            f"expected {len(expected)} controller reports, saw {len(reported)}"
        )

    first, node = min(starts)
    return {
        "workers": sorted(observed - {"main"}),
        "passed": len(executed),
        "exit_status": status,
        "first_node": node,
        "first_setup_ns": first - start,
        "exit_ns": end - start,
    }
