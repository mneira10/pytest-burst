"""Validate traces outside the launch-to-exit interval."""

from pathlib import Path

REPORTS = ("setup", "call", "teardown")
EXECUTION = ("setup", "execute", "call", "teardown")


def check_events(
    stream, header, controller, expected, completed, start, end, *, first_calls=None
):
    # Controller reports for several items can interleave. Remember only items
    # still in progress here. Share the completed set across worker processes.
    phases = REPORTS if controller else EXECUTION
    worker = header[1]
    pending = {}
    first = None
    starts = []
    for line in stream:
        fields = line.rstrip("\n").split("\t")
        if fields[0] == "session":  # Legacy traces can contain multiple sessions.
            if first_calls is not None or fields != header:
                raise ValueError(f"unexpected additional session for {worker}")
            if pending or first:
                raise ValueError("incomplete session")
            first = None
            continue
        if fields[0] == "first":
            _, timestamp, node = fields
            setup = int(timestamp)
            if controller or first is not None or not node or not start <= setup <= end:
                raise ValueError("unexpected first setup timestamp")
            first = node
            starts.append((setup, node))
            continue
        if fields[0] == "execute":
            # Only the first call in a timed trace carries a timestamp. Bind it
            # to the execution itself, then check the usual report sequence.
            if first_calls is not None and worker not in first_calls:
                if not starts or len(fields) != 3:
                    raise ValueError(f"missing or unexpected first call for {worker}")
                phase, node, timestamp = fields
                setup, first_node = starts[0]
                call = int(timestamp)
                if node != first_node or not setup <= call <= end:
                    raise ValueError(f"invalid first call for {worker}")
                first_calls[worker] = call - start
            else:
                if len(fields) != 2:
                    raise ValueError(f"unexpected call timestamp for {worker}")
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
    *,
    require_active: bool = False,
) -> dict:
    """Check execution and reports against the expected nodes.

    For parallel runs with BURST_BENCH_STARTS=1, require_active also verifies
    participation by every worker and returns their timings relative to launch.
    """
    if status != 0:
        raise ValueError(f"exit status {status}, expected 0")

    parallel = engine != "serial"
    if require_active and not parallel:
        raise ValueError("active worker timings require a parallel engine")
    required = {f"gw{i}" for i in range(workers)} if parallel else {"main"}
    executed = set()
    reported = set()
    observed = set()
    starts = []
    sessions = {}
    setups = {}
    calls = {}
    passed = {}
    for path in directory.iterdir():
        with path.open(encoding="utf-8") as stream:
            header = stream.readline().rstrip("\n").split("\t")
            if len(header) not in (3, 4) or header[0] != "session":
                raise ValueError(f"missing session header in {path.name}")
            _, worker, count, *timestamp = header
            if worker in observed or worker not in required | {"main"}:
                raise ValueError(f"unexpected or duplicate worker {worker}")
            if int(count) != (0 if worker == "main" else workers):
                raise ValueError(f"wrong worker count from {worker}: {count}")
            observed.add(worker)
            if require_active and not timestamp:
                raise ValueError(f"missing session timestamp for {worker}")
            session = int(timestamp[0]) if timestamp else start
            if not start <= session <= end:
                raise ValueError(f"invalid session timestamp for {worker}")
            if require_active:
                sessions[worker] = session - start
            controller = parallel and worker == "main"
            completed = reported if controller else executed
            before = len(completed)
            local = check_events(
                stream,
                header,
                controller,
                expected,
                completed,
                start,
                end,
                first_calls=calls if timestamp else None,
            )
            starts.extend(local)
            if local and local[0][0] < session:
                raise ValueError(f"setup before session start for {worker}")
            if require_active and not controller:
                passed[worker] = len(completed) - before
                if not passed[worker] or not local or worker not in calls:
                    raise ValueError(f"inactive worker {worker}")
                setups[worker] = local[0][0] - start

    if not required <= observed:
        raise ValueError(f"missing workers: {sorted(required - observed)}")
    if executed != expected or not starts:
        raise ValueError(f"expected {len(expected)} executions, saw {len(executed)}")
    # The native launcher also starts a pytest controller (src/cli.rs).
    if parallel and reported != expected:
        raise ValueError(
            f"expected {len(expected)} controller reports, saw {len(reported)}"
        )

    first, node = min(starts)
    result = {
        "workers": sorted(observed - {"main"}),
        "passed": len(executed),
        "exit_status": status,
        "first_node": node,
        "first_setup_ns": first - start,
        "exit_ns": end - start,
    }
    if require_active:
        controller_session = sessions.pop("main")
        if any(session < controller_session for session in sessions.values()):
            raise ValueError("worker session started before controller")
        result.update(
            controller_session_ns=controller_session,
            worker_session_ns=sessions,
            worker_setup_ns=setups,
            worker_call_ns=calls,
            worker_passed=passed,
        )
    return result
