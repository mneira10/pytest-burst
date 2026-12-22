"""Ownership changes before setup or at a completed teardown boundary."""

from __future__ import annotations

from itertools import chain
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from .worker import Worker


def can_receive(session: pytest.Session) -> bool:
    # request.getfixturevalue() can reach fixtures absent from the static
    # closure. Even an apparently unused shared project fixture vetoes a split.
    manager = session._fixturemanager
    if hasattr(manager, "_get_all_fixture_defs"):
        registered = manager._get_all_fixture_defs()
    elif hasattr(manager, "_arg2fixturedefs"):
        registered = chain.from_iterable(manager._arg2fixturedefs.values())
    else:
        return False
    for fixture in registered:
        module = getattr(fixture.func, "__module__", None) or ""
        if (
            fixture.scope != "function"
            and module != "pytest_burst.plugin"
            and not module.startswith("_pytest.")
        ):
            return False
    return True


def independent(session: pytest.Session, items: list[pytest.Item]) -> bool:
    if not can_receive(session):
        return False
    # Be conservative about both fixture dependencies (including autouse
    # and xunit setup) and parametrization overriding a fixture's scope.
    for item in items:
        if not isinstance(item, pytest.Function):
            return False
        callspec = getattr(item, "callspec", None)
        if callspec and any(
            s.value != "function" for s in callspec._arg2scope.values()
        ):
            return False
        for definitions in item._fixtureinfo.name2fixturedefs.values():
            for fixture in definitions:
                if fixture.scope == "function":
                    continue
                # These are worker-local metadata, safe to read on either peer.
                if (getattr(fixture.func, "__module__", None), fixture.argname) not in {
                    ("pytest_burst.plugin", "worker_id"),
                    ("pytest_burst.plugin", "testrun_uid"),
                    ("_pytest.fixtures", "pytestconfig"),
                }:
                    return False
    return True


def prepare(
    worker: Worker,
    session: pytest.Session,
    items: list[pytest.Item],
    command: dict[str, Any],
) -> bool:
    """Return True only after an exact start grant. False means cancellation."""
    task = worker.task_id
    nodeids = [item.nodeid for item in items]
    splittable = (
        not worker.collect_reports
        and bool(nodeids)
        and len(set(nodeids)) == len(nodeids)
        and independent(session, items)
    )
    worker.send("prepared", task_id=task, nodeids=nodeids, splittable=splittable)
    take = command.get("take")
    if take is not None:
        if (
            not splittable
            or not isinstance(take, list)
            or [type(i) for i in take] != [int, int]
            or not 0 < take[0] < take[1] <= len(items)
        ):
            raise ValueError("invalid recipient selection")
        items[:] = items[slice(*take)]

    return _grant(worker, session, items, splittable and take is None)


def checkpoint(worker: Worker, session: pytest.Session, completed: int) -> bool:
    worker.send("checkpoint", task_id=worker.task_id, completed=completed)
    return _grant(worker, session, session.items, True, completed)


def _grant(
    worker: Worker,
    session: pytest.Session,
    items: list[pytest.Item],
    may_release: bool,
    completed: int = 0,
) -> bool:
    task = worker.task_id
    grant = worker.receive()
    if completed and grant.get("type") == "continue_batch":
        if (
            type(grant.get("task_id")) is not int
            or grant["task_id"] != task
            or type(grant.get("completed")) is not int
            or grant["completed"] != completed
        ):
            raise ValueError("stale batch checkpoint")
        return True
    released = False
    # A single pause can hand disjoint suffixes to several recipients.
    while grant.get("type") == "release_batch":
        removed = grant.get("nodeids")
        transfer = grant.get("transfer_id")
        recipient = grant.get("recipient")
        if (
            not may_release
            or type(grant.get("task_id")) is not int
            or grant["task_id"] != task
            or type(transfer) is not int
            or type(recipient) is not int
            or not isinstance(removed, list)
            or not 0 < len(removed) < len(items) - completed
            or removed != [item.nodeid for item in items[-len(removed) :]]
            or (completed and not released and not independent(session, items))
        ):
            raise ValueError("invalid batch release")
        # This is session.items, the actual queue consumed by runtestloop.
        # No item can start while this worker waits for either command.
        del items[-len(removed) :]
        released = True
        worker.send(
            "released",
            task_id=task,
            transfer_id=transfer,
            recipient=recipient,
            nodeids=removed,
        )
        grant = worker.receive()
    if completed and not released and grant.get("type") != "shutdown":
        raise ValueError("expected continuation or release at checkpoint")

    if grant.get("type") == "shutdown":
        return False
    if (
        grant.get("type") != "start_batch"
        or type(grant.get("task_id")) is not int
        or grant["task_id"] != task
        or grant.get("nodeids") != [item.nodeid for item in items]
    ):
        raise ValueError("start does not match prepared items")
    session.testscollected = len(items)
    return True
