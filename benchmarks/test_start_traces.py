"""Per-worker start times must come from verified executions."""

from contextlib import ExitStack
from types import SimpleNamespace

import bench
import pytest
from validation import validate


def reports(node, execution=""):
    return (
        f"setup\tpassed\t{node}\n{execution}"
        f"call\tpassed\t{node}\nteardown\tpassed\t{node}\n"
    )


def executed(node, call=None):
    suffix = "" if call is None else f"\t{call}"
    return reports(node, f"execute\t{node}{suffix}\n")


@pytest.fixture
def traces(tmp_path):
    (tmp_path / "main").write_text(
        "session\tmain\t0\t15\n" + reports("a") + reports("b") + reports("c")
    )
    (tmp_path / "one").write_text(
        "session\tgw0\t2\t25\nfirst\t40\ta\n" + executed("a", 50) + executed("c")
    )
    (tmp_path / "two").write_text(
        "session\tgw1\t2\t20\nfirst\t30\tb\n" + executed("b", 60)
    )
    return tmp_path


def active(traces):
    return validate(traces, {"a", "b", "c"}, "burst", 2, 0, 10, 90, require_active=True)


def test_offsets_and_counts_follow_each_worker(traces):
    # gw1 enters setup first, but gw0 reaches the call hook first.
    assert active(traces) == {
        "workers": ["gw0", "gw1"],
        "passed": 3,
        "exit_status": 0,
        "first_node": "b",
        "first_setup_ns": 20,
        "exit_ns": 80,
        "controller_session_ns": 5,
        "worker_session_ns": {"gw0": 15, "gw1": 10},
        "worker_setup_ns": {"gw0": 30, "gw1": 20},
        "worker_call_ns": {"gw0": 40, "gw1": 50},
        "worker_passed": {"gw0": 2, "gw1": 1},
    }


def test_idle_worker_only_allowed_by_default(traces):
    (traces / "two").write_text("session\tgw1\t2\t20\n")
    with (traces / "one").open("a") as stream:
        stream.write(executed("b"))
    row = validate(traces, {"a", "b", "c"}, "xdist", 2, 0, 10, 90)
    assert row["workers"] == ["gw0", "gw1"] and row["passed"] == 3
    assert "worker_call_ns" not in row
    with pytest.raises(ValueError, match="inactive worker gw1"):
        active(traces)


def test_legacy_worker_can_run_multiple_sessions_by_default(tmp_path):
    (tmp_path / "main").write_text("session\tmain\t0\n" + reports("a") + reports("b"))
    (tmp_path / "one").write_text(
        "session\tgw0\t1\nfirst\t30\ta\n"
        + executed("a")
        + "session\tgw0\t1\nfirst\t60\tb\n"
        + executed("b")
    )
    args = (tmp_path, {"a", "b"}, "burst", 1, 0, 10, 90)
    assert validate(*args) == {
        "workers": ["gw0"],
        "passed": 2,
        "exit_status": 0,
        "first_node": "a",
        "first_setup_ns": 20,
        "exit_ns": 80,
    }
    with pytest.raises(ValueError, match="missing session timestamp"):
        validate(*args, require_active=True)


def test_serial_fallback_cannot_supply_worker_timings(tmp_path):
    (tmp_path / "main").write_text(
        "session\tmain\t0\t15\nfirst\t40\ta\n"
        + executed("a", 50)
        + executed("b")
        + executed("c")
    )
    with pytest.raises(ValueError, match="unexpected first setup"):
        active(tmp_path)


@pytest.mark.parametrize(
    ("file", "old", "new"),
    [
        ("main", "0\t15", "0"),
        ("main", "0\t15", "0\t9"),
        ("main", "0\t15", "0\t21"),
        ("main", reports("b"), ""),
        ("one", "2\t25", "2"),
        ("one", "2\t25", "2\t91"),
        ("one", "first\t40\ta\n", ""),
        ("one", "first\t40\ta", "first\t24\ta"),
        ("one", "first\t40\ta", "first\t40\tc"),
        ("one", "execute\ta\t50", "execute\ta"),
        ("one", "execute\ta\t50", "execute\ta\t39"),
        ("one", "execute\ta\t50", "execute\ta\t91"),
        ("one", "execute\ta\t50", "execute\ta\tbad"),
        ("one", "execute\ta\t50", "execute\ta\t50\nexecute\ta"),
        ("one", "execute\tc", "execute\tc\t70"),
        (
            "one",
            executed("c"),
            "session\tgw0\t2\t25\nfirst\t60\tc\n" + executed("c", 70),
        ),
        ("one", executed("c"), executed("c") + executed("b")),
    ],
)
def test_reject_invalid_active_trace(traces, file, old, new):
    path = traces / file
    original = path.read_text()
    assert old in original
    path.write_text(original.replace(old, new))
    with pytest.raises(ValueError):
        active(traces)


def test_first_call_must_match_first_setup_even_with_complete_reports(traces):
    (traces / "one").write_text(
        "session\tgw0\t2\t25\nfirst\t40\ta\nsetup\tpassed\ta\n"
        + executed("c", 50)
        + "execute\ta\ncall\tpassed\ta\nteardown\tpassed\ta\n"
    )
    with pytest.raises(ValueError, match="invalid first call"):
        active(traces)


@pytest.mark.parametrize("timed", [False, True])
def test_probe_timestamps_only_the_first_call_when_enabled(
    tmp_path, monkeypatch, timed
):
    monkeypatch.syspath_prepend(str(bench.PROBE.parent))
    import burst_bench_probe as probe

    monkeypatch.setenv("BURST_BENCH_TRACE", str(tmp_path))
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw0")
    monkeypatch.setenv("PYTEST_XDIST_WORKER_COUNT", "2")
    monkeypatch.setenv("PYTEST_BURST_WORKER", "1")
    monkeypatch.delenv("BURST_BENCH_STARTS", raising=False)
    if timed:
        monkeypatch.setenv("BURST_BENCH_STARTS", "1")
    ticks = iter([25, 40, 50] if timed else [40])
    monkeypatch.setattr(probe, "time", SimpleNamespace(monotonic_ns=ticks.__next__))
    with ExitStack() as stack:
        config = SimpleNamespace(add_cleanup=stack.callback)
        probe.pytest_sessionstart(SimpleNamespace(config=config))
        for node in ("a", "c"):
            item = SimpleNamespace(nodeid=node)
            probe.pytest_runtest_setup(item)
            probe.pytest_runtest_call(item)
            if timed:
                probe.trace.flush()
                (path,) = tmp_path.iterdir()
                assert f"execute\t{node}" not in path.read_text()
            probe.record_body(node)
    (path,) = tmp_path.iterdir()
    session = "\t25" if timed else ""
    call = "\t50" if timed else ""
    assert path.read_text() == (
        f"session\tgw0\t2{session}\nfirst\t40\ta\nexecute\ta{call}\nexecute\tc\n"
    )


def test_timed_probe_rejects_non_burst_workers(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(bench.PROBE.parent))
    import burst_bench_probe as probe

    monkeypatch.setenv("BURST_BENCH_TRACE", str(tmp_path))
    monkeypatch.setenv("BURST_BENCH_STARTS", "1")
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw0")
    monkeypatch.delenv("PYTEST_BURST_WORKER", raising=False)
    with ExitStack() as stack, pytest.raises(pytest.UsageError, match="Burst workers"):
        config = SimpleNamespace(add_cleanup=stack.callback)
        probe.pytest_sessionstart(SimpleNamespace(config=config))
