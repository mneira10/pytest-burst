"""The paused interval between pytest collection and the first item setup."""

from __future__ import annotations

from itertools import chain
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from .worker import Worker


def _independent(session: pytest.Session, items: list[pytest.Item]) -> bool:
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
        module = fixture.func.__module__
        if (
            fixture.scope != "function"
            and module != "pytest_burst.plugin"
            and not module.startswith("_pytest.")
        ):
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
                if (fixture.func.__module__, fixture.argname) not in {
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
        and _independent(session, items)
    )
    worker.send("prepared", task_id=task, nodeids=nodeids, splittable=splittable)
    take_from = command.get("take_from")
    if take_from is not None:
        if (
            not splittable
            or type(take_from) is not int
            or not 0 < take_from < len(items)
        ):
            raise ValueError("invalid recipient selection")
        del items[:take_from]

    grant = worker.receive()
    if grant.get("type") == "release_batch":
        removed = grant.get("nodeids")
        transfer = grant.get("transfer_id")
        recipient = grant.get("recipient")
        if (
            not splittable
            or take_from is not None
            or type(grant.get("task_id")) is not int
            or grant["task_id"] != task
            or type(transfer) is not int
            or type(recipient) is not int
            or not isinstance(removed, list)
            or not 0 < len(removed) < len(items)
            or removed != [item.nodeid for item in items[-len(removed) :]]
        ):
            raise ValueError("invalid batch release")
        # This is session.items, the actual queue consumed by runtestloop.
        # No item can start while this worker waits for either command.
        del items[-len(removed) :]
        worker.send(
            "released",
            task_id=task,
            transfer_id=transfer,
            recipient=recipient,
            nodeids=removed,
        )
        grant = worker.receive()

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
