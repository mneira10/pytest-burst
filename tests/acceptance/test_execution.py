"""Cold execution, ownership, cancellation and counterexamples."""

import os
import re
from collections import Counter

import pytest

from .project import BURST, SERIAL, XDIST, run

SIGNAL = """
    from pathlib import Path
    from probe import record, wait_for

    def test_signal(request):
        wait_for(Path("collecting").exists, "other file never started importing")
        record(request)
        Path("started").touch()
"""

WAIT = """
    from pathlib import Path
    from probe import record, wait_for

    Path("collecting").touch()
    wait_for(Path("started").exists, "collection barrier detected")
"""


@pytest.mark.parametrize("runner", [SERIAL, XDIST, *BURST])
def test_execution_during_collection(tmp_path, runner):
    files = {
        "test_a.py": SIGNAL,
        "test_b.py": WAIT + "    def test_after(request):\n        record(request)\n",
    }
    result = run(tmp_path, runner, files, barrier=True)
    if runner not in BURST:
        # A runner that collects the whole suite cannot release the import.
        assert result.status != 0
        assert "RuntimeError: collection barrier detected" in result.output
        # xdist can run test_a *after* both workers report the import error.
        assert all(e.nodeid == "test_a.py::test_signal" for e in result.events)
        return
    result.check(0, ["test_a.py::test_signal", "test_b.py::test_after"])
    result.check_workers()


@pytest.mark.parametrize("runner", BURST)
def test_error_after_execution_does_not_replay(tmp_path, runner):
    files = {
        "test_a.py": SIGNAL,
        "test_b.py": WAIT + '    raise RuntimeError("late collection error")\n',
    }
    result = run(tmp_path, runner, files)
    result.check(2, ["test_a.py::test_signal"])
    assert "RuntimeError: late collection error" in result.output
    assert result.events[0].burst == "1"


@pytest.mark.parametrize("runner", [XDIST, *BURST])
def test_worker_identity(tmp_path, runner):
    source = """
        from pathlib import Path
        from probe import record, wait_for

        def test_pair(request, worker_id):
            record(request)
            Path(worker_id).touch()
            wait_for(lambda: Path("gw0").exists() and Path("gw1").exists(),
                     "both workers must start")
    """
    result = run(tmp_path, runner, {"test_a.py": source, "test_b.py": source})
    result.check(0, ["test_a.py::test_pair", "test_b.py::test_pair"])
    result.check_workers()


def test_progress_cannot_split_a_scheduler_trace(tmp_path):
    # Force the write order observed when pytest reports progress in the
    # middle of a multi-write scheduler diagnostic.
    source = """
        import os

        def test_writes():
            os.write(2, b"burst: gw1 stole task 4 from gw0: ")
            os.write(1, b".progress.")
            os.write(2, b"test_unit_4.py::test_start\\n")
    """
    result = run(tmp_path, "serial", {"test_io.py": source}, "-s", trace=True)
    assert result.status == 0, result.output
    assert ".progress." in result.output
    assert (
        "burst: gw1 stole task 4 from gw0: test_unit_4.py::test_start" in result.output
    )


@pytest.mark.parametrize("runner", BURST)
def test_steal_while_one_worker_is_busy(tmp_path, runner):
    # Whichever test starts first holds its worker until all five peers finish.
    # No assumption about which file discovery or either process sees first.
    source = """
        from pathlib import Path
        from probe import record, wait_for

        def test_piece(request):
            record(request)
            try:
                Path("busy").mkdir()
            except FileExistsError:
                record(request, "end")
                Path("busy", Path(__file__).stem + ".done").touch()
            else:
                wait_for(lambda: len(list(Path("busy").iterdir())) == 5,
                         "idle worker did not drain pending files")
                record(request, "end")
    """
    files = {f"test_piece_{i}.py": source for i in range(6)}
    result = run(tmp_path, runner, files, trace=True)
    result.check(0, [f"{name}::test_piece" for name in files])
    result.check_workers()

    owners = {}
    for name in files:
        events = [e for e in result.events if e.nodeid == f"{name}::test_piece"]
        assert [e.phase for e in events] == ["call", "end"]
        assert events[0].pid == events[1].pid
        owners[name] = events[0].worker
    counts = Counter(owners.values())
    assert sorted(counts.values()) == [1, 5]
    steals = re.findall(
        r"burst: (gw\d+) stole task \d+ from (gw\d+): .*?(test_piece_\d+\.py)",
        result.output,
    )
    assert any(counts[recipient] == 5 for recipient, _, _ in steals), result.output
    for recipient, donor, name in steals:
        assert donor != recipient
        assert owners[name] == recipient


@pytest.mark.parametrize("runner", [XDIST, *BURST])
def test_worker_crash_fails_without_retry(tmp_path, runner):
    files = {
        "test_lost.py": """
            import os
            from probe import record

            def test_lost(request):
                record(request)
                os._exit(23)
        """,
    }
    args = ("--max-worker-restart=0",) if runner == "xdist" else ()
    result = run(tmp_path, runner, files, *args)
    assert result.status in (1, 2, 3), result.output
    result.check_calls(["test_lost.py::test_lost"])
    assert result.events[0].worker in ("gw0", "gw1")
    assert re.search(r"\b(?:worker|gw[01])\b", result.output, re.IGNORECASE)


@pytest.mark.skipif(os.name != "posix", reason="uses POSIX SIGINT delivery")
@pytest.mark.parametrize("runner", [SERIAL, "plugin"])
def test_interrupt_after_test_starts(tmp_path, runner):
    files = {
        "test_stop.py": """
            from pathlib import Path
            from probe import record, wait_for

            def test_stop(request):
                record(request)
                Path("interrupt-now").touch()
                wait_for(lambda: False, "did not receive SIGINT")
        """,
    }
    result = run(tmp_path, runner, files, interrupt=True)
    result.check(2, ["test_stop.py::test_stop"])
    if runner in BURST:
        assert result.events[0].worker in ("gw0", "gw1")
    assert re.search(
        r"\b(?:KeyboardInterrupt|interrupt(?:ed)?)\b", result.output, re.IGNORECASE
    )
    assert "RuntimeError: did not receive SIGINT" not in result.output


@pytest.mark.parametrize("runner", [SERIAL])
def test_ledger_detects_duplicate_calls(tmp_path, runner):
    files = {
        "test_twice.py": """
            from probe import record

            def test_twice(request):
                record(request)
        """,
    }
    result = run(
        tmp_path, runner, files, "--keep-duplicates", "test_twice.py", "test_twice.py"
    )
    expected = ["test_twice.py::test_twice"]
    result.check(0, expected * 2)
    with pytest.raises(AssertionError):
        result.check(0, expected)
