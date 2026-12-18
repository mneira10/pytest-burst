"""Check the observer and wall-time accounting with deterministic clocks."""

import importlib.util
import json
import os
import sys
from contextlib import ExitStack
from types import SimpleNamespace

import pytest
import timeline


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def protocol(node, start, end):
    return {
        "start_ns": start,
        "call_start_ns": start + 1,
        "call_end_ns": end - 1,
        "end_ns": end,
        "nodeid": node,
    }


def test_observer_keeps_the_execution_hook_set(tmp_path, monkeypatch):
    base = load("_base_probe", timeline.bench.PROBE)
    monkeypatch.setitem(sys.modules, "_base_probe", base)
    probe = load("burst_bench_probe", timeline.HERE / "probe.py")
    monkeypatch.setattr(probe, "monotonic_ns", iter(range(7)).__next__)
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw0")
    monkeypatch.delenv("BURST_BENCH_STARTS", raising=False)
    monkeypatch.setenv("BURST_BENCH_TRACE", str(tmp_path))
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    monkeypatch.setenv("BURST_TIMELINE", str(profiles))
    manager = pytest.PytestPluginManager()
    manager.register(probe)

    class Runner:
        def pytest_runtest_protocol(self, item):
            manager.hook.pytest_runtest_call(item=item)

    manager.register(Runner())
    with ExitStack() as stack:
        config = SimpleNamespace(pluginmanager=manager, add_cleanup=stack.callback)
        item = SimpleNamespace(nodeid="a")
        session = SimpleNamespace(config=config, items=[item])
        manager.hook.pytest_sessionstart(session=session)
        assert {h.name for h in manager.get_hookcallers(probe)} == {
            "pytest_sessionstart",
            "pytest_runtest_setup",
            "pytest_runtest_call",
            "pytest_runtest_logreport",
        }
        manager.hook.pytest_collection(session=session)
        manager.hook.pytest_runtest_protocol(item=item, nextitem=None)
        session.items.clear()
    data = json.loads((profiles / str(os.getpid())).read_bytes())
    assert data["session_ns"] == 0
    assert data["events"] == [
        {"start_ns": 1, "end_ns": 2, "collected": ["a"]},
        protocol("a", 3, 6),
    ]


def test_equal_calls_can_have_different_costs(tmp_path):
    trace, profiles = tmp_path / "trace", tmp_path / "profiles"
    trace.mkdir()
    profiles.mkdir()
    controller = "session\tmain\t0\n"
    for i, node in enumerate(("a", "b")):
        setup = f"setup\tpassed\t{node}\n"
        reports = f"call\tpassed\t{node}\nteardown\tpassed\t{node}\n"
        controller += setup + reports
        (trace / str(i)).write_text(
            f"session\tgw{i}\t2\nfirst\t141\t{node}\n{setup}execute\t{node}\n{reports}"
        )
        data = {
            "session_ns": 120,
            "burst": True,
            "events": [
                {"start_ns": 122, "end_ns": 132, "collected": ["a", "b"]},
                protocol(node, 140, 150 + i * 30),
            ],
        }
        (profiles / str(i)).write_text(json.dumps(data))
    (trace / "2").write_text(controller)
    (profiles / "2").write_text(json.dumps({"session_ns": 110, "events": []}))

    def analyze():
        return timeline.analyze(
            tmp_path, "burst-pytest", "loadfile", {"a", "b"}, 100, 200, 0
        )

    result = analyze()
    a, b = result["summary"].values()
    assert result["controller_session_ns"] == 10
    assert result["after_workers_ns"] == 20
    assert a["calls"] == b["calls"] == 1
    assert a["collected"] == b["collected"] == 2
    assert a["first_call_ns"] == b["first_call_ns"] == 41
    assert (a["call_ns"], b["call_ns"]) == (8, 38)
    assert (a["tail_gap_ns"], b["tail_gap_ns"]) == (30, 0)
    for row in (a, b):
        assert row["collection_ns"] == row["gaps_ns"] == 10
        parts = ("session_ns", "collection_ns", "protocol_ns", "gaps_ns", "tail_gap_ns")
        total = sum(row[key] for key in parts) + result["after_workers_ns"]
        assert total == result["exit_ns"]

    # The global set of executions would still agree after swapping PIDs.
    left, right = profiles / "0", profiles / "1"
    first = left.read_bytes()
    left.write_bytes(right.read_bytes())
    right.write_bytes(first)
    with pytest.raises(ValueError, match="execution trace"):
        analyze()


def test_worker_without_assignments_does_not_invent_a_first_call():
    profile = {"session_ns": 7, "first_setup_ns": None, "events": []}
    idle = timeline.summarize(profile, [], {"a"}, False, 20)
    assert idle["first_call_ns"] is None
    assert idle["last_event_ns"] == 7
    assert idle["protocol_ns"] == idle["gaps_ns"] == idle["collection_ns"] == 0
    with pytest.raises(ValueError, match="full collection"):
        timeline.summarize(profile, [], {"a"}, True, 20)


def test_streaming_recollection_and_invalid_events():
    item = protocol("a", 4, 7)
    events = [
        {"start_ns": 2, "end_ns": 3, "collected": ["a"]},
        item,
        {"start_ns": 8, "end_ns": 12, "collected": ["b"]},
        protocol("b", 12, 15),
    ]
    profile = {"session_ns": 1, "first_setup_ns": 4, "events": events}

    def summarize(full=False):
        return timeline.summarize(profile, ["a", "b"], {"a", "b"}, full, 16)

    assert summarize()["collection_ns"] == 5
    assert summarize()["gaps_ns"] == 3
    with pytest.raises(ValueError, match="full collection"):
        summarize(full=True)
    for change, reason in [
        ({"start_ns": 2}, "overlapping"),
        ({"start_ns": 5}, "first setup"),
        ({"call_end_ns": 8}, "outside protocol"),
        ({"nodeid": "b"}, "outside its collection"),
    ]:
        events[1] = dict(item, **change)
        with pytest.raises(ValueError, match=reason):
            summarize()
