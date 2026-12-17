"""Full collection and indexed execution for explicit placement modes."""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING, Any

import pytest
from pytest import ExitCode

if TYPE_CHECKING:
    from .worker import Worker


def _key(item: pytest.Item, dist: str) -> str | None:
    if dist == "loadfile":
        return str(item.path)
    if dist == "loadscope":
        scope = item.getparent(pytest.Class) or item.getparent(pytest.Module)
        if scope is None:
            raise ValueError(f"no pytest class or module for {item.nodeid}")
        return scope.nodeid
    if dist == "loadgroup":
        # Match xdist's combined name, including inherited and parameter
        # marks. An unmarked occurrence is independent of every named group.
        names = {
            str(mark.args[0] if mark.args else mark.kwargs.get("name", "default"))
            for mark in item.iter_markers("xdist_group")
        }
        return "_".join(sorted(names)) if names else None
    raise ValueError(f"unknown placement mode {dist!r}")


def _collect(
    worker: Worker, session: pytest.Session, command: dict[str, Any]
) -> ExitCode:
    config = session.config
    config.args = config.option.file_or_dir = command["paths"]
    config.option.loadgroup = command["dist"] == "loadgroup"
    try:
        config.hook.pytest_collection(session=session)
    except pytest.UsageError as exc:
        for message in exc.args:
            print(f"ERROR: {message}", file=sys.stderr, flush=True)
        status = ExitCode.USAGE_ERROR
    else:
        if session.shouldfail or session.shouldstop:
            raise RuntimeError(session.shouldfail or session.shouldstop)
        if session.testsfailed:
            status = ExitCode.INTERRUPTED
        elif not session.items:
            status = ExitCode.NO_TESTS_COLLECTED
        else:
            status = ExitCode.OK

    items = []
    if status == ExitCode.OK:
        items = [(item.nodeid, _key(item, command["dist"])) for item in session.items]
    task_id = command["task_id"]
    worker.send("placement", task_id=task_id, items=items)
    for data in worker.collect_reports:
        worker.send("collect_report", task_id=task_id, data=data)
    worker.send("done", task_id=task_id, exitstatus=status)
    return status


def serve_placement(
    worker: Worker, session: pytest.Session, command: dict[str, Any]
) -> ExitCode:
    status = _collect(worker, session, command)
    seen = {command["task_id"]}
    # Keep indices stable even if a test modifies request.session.items.
    items = tuple(session.items)
    remaining = set(range(len(items)))
    lookahead = None
    while True:
        command = worker.receive()
        if command.get("type") == "shutdown":
            return status
        task_id = command.get("task_id")
        indices = command.get("indices")
        if (
            command.get("type") != "run_placement"
            or status not in (ExitCode.OK, ExitCode.TESTS_FAILED)
            or type(task_id) is not int
            or task_id in seen
            or not isinstance(indices, list)
            or not indices
            or (len(seen) > 1 and indices[0] != lookahead)
        ):
            raise ValueError("unexpected placement assignment")
        seen.add(task_id)
        for index in indices:
            if type(index) is not int or index not in remaining:
                raise ValueError(f"invalid or repeated placement index {index!r}")
            remaining.remove(index)
        lookahead = command["next_index"]
        if lookahead is not None and (
            type(lookahead) is not int or lookahead not in remaining
        ):
            raise ValueError("invalid placement lookahead")

        worker.task_id = task_id
        worker.send(
            "collected", task_id=task_id, nodeids=[items[i].nodeid for i in indices]
        )
        failures = session.testsfailed
        for offset, index in enumerate(indices):
            worker.item_index = offset
            # The next unit is reserved but has no authorization to run yet.
            # pytest can keep all common scopes alive across this boundary.
            following = indices[offset + 1] if offset + 1 < len(indices) else lookahead
            session.config.hook.pytest_runtest_protocol(
                item=items[index],
                nextitem=items[following] if following is not None else None,
            )
            if session.shouldfail or session.shouldstop:
                raise RuntimeError(session.shouldfail or session.shouldstop)
        result = ExitCode.OK
        if session.testsfailed > failures:
            result = status = ExitCode.TESTS_FAILED
        worker.send("done", task_id=task_id, exitstatus=result)
