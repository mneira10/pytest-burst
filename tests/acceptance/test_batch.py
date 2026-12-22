"""End-to-end splits with the installed entry points and real pytest workers."""

import json
import subprocess
import xml.etree.ElementTree as ET
from collections import Counter
from textwrap import dedent

import pytest

from .project import BURST, _command


def invoke(root, source, *args, runner="native", split="1", fault=""):
    (root / "test_work.py").write_text(dedent(source), encoding="utf-8")
    command, env = _command(runner, ["-q", *args])
    env["PYTEST_BURST_TRACE"] = "1"
    if split is not None:
        env["PYTEST_BURST_SPLIT"] = split
    if fault:
        env["FAULT"] = fault
        (root / "conftest.py").write_text(FAULTS, encoding="utf-8")
    return subprocess.run(
        command,
        env=env,
        check=False,
        cwd=root,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        encoding="utf-8",
        errors="replace",
        timeout=45,
    )


PRELUDE = """
    import os
    from pathlib import Path
    import pytest

    worker = os.environ["PYTEST_XDIST_WORKER"]
    def log(phase, i):
        with Path(worker + ".log").open("a") as out:
            print(phase, i, file=out)

    @pytest.fixture
    def resource(i):
        log("setup", i)
        yield
        log("teardown", i)

"""

WORK = (
    PRELUDE
    + """
    @pytest.mark.parametrize("i", range(65))
    def test_work(i, resource, worker_id):
        assert worker == worker_id
        log("call", i)
"""
)


def records(root):
    return {path.stem: path.read_text().splitlines() for path in root.glob("gw*.log")}


def expected(indices):
    return [f"{phase} {i}" for i in indices for phase in ("setup", "call", "teardown")]


@pytest.mark.parametrize("runner", BURST)
@pytest.mark.parametrize("eager", [False, True])
def test_same_file_once_with_balanced_fixture_lifetimes(tmp_path, runner, eager):
    source = WORK
    if eager:
        source += """
        if i in (0, 33):
            from time import monotonic, sleep
            deadline = monotonic() + 10
            while len(list(Path().glob("gw*.log"))) != 2:
                assert monotonic() < deadline, "peer never started setup"
                sleep(0.01)
        """
    result = invoke(tmp_path, source, runner=runner, split="1" if eager else "0")
    assert result.returncode == 0, result.stdout
    logs = records(tmp_path)
    history = tmp_path / ".pytest_cache/d/pytest-burst/durations.json"
    assert history.exists() == (not eager)
    if eager:
        assert "released 32 items" in result.stdout
        assert set(logs) == {"gw0", "gw1"}
        assert sorted(logs.values()) == sorted(
            [expected(range(33)), expected(range(33, 65))]
        )
    else:
        assert list(logs.values()) == [expected(range(65))]


def test_filtered_selection_and_junit(tmp_path):
    source = (
        WORK
        + """
        if i == 1:
            pytest.skip("offline")
        if i == 62:
            assert 4 == 7
        if i == 63:
            pytest.xfail("known")

    def test_ignore():
        assert False
    """
    )
    result = invoke(tmp_path, source, "-k", "not ignore", "--junitxml=report.xml")
    assert result.returncode == 1, result.stdout
    assert len(records(tmp_path)) == 2, result.stdout
    assert "assert 4 == 7" in result.stdout
    assert not (tmp_path / ".pytest_cache/d/pytest-burst/durations.json").exists()
    (suite,) = ET.parse(tmp_path / "report.xml").getroot().findall("testsuite")
    assert [suite.get(k) for k in ("tests", "failures", "skipped", "errors")] == [
        "65",
        "1",
        "2",
        "0",
    ]
    assert Counter(c.get("name") for c in suite.findall("testcase")) == Counter(
        f"test_work[{i}]" for i in range(65)
    )


@pytest.mark.parametrize("scope", ["class", "module", "package", "session"])
def test_shared_autouse_fixture_stays_local(tmp_path, scope):
    source = (
        PRELUDE
        + f"""
    @pytest.fixture(scope="{scope}", autouse=True)
    def shared():
        log("open", -1)
        yield
        log("close", -1)

    class TestGroup:
        @pytest.mark.parametrize("i", range(65))
        def test_work(self, i, resource):
            log("call", i)
    """
    )
    result = invoke(tmp_path, source)
    assert result.returncode == 0, result.stdout
    assert "released" not in result.stdout
    assert list(records(tmp_path).values()) == [
        ["open -1", *expected(range(65)), "close -1"]
    ]


def test_dynamic_shared_fixture_stays_local(tmp_path):
    source = (
        WORK.replace(
            "def resource(i):",
            'def resource(i, request):\n        request.getfixturevalue("store")',
        )
        + """
    @pytest.fixture(scope="module")
    def store():
        log("open", -1)
        yield
        log("close", -1)
    """
    )
    result = invoke(tmp_path, source)
    assert result.returncode == 0, result.stdout
    assert list(records(tmp_path).values()) == [
        ["open -1", *expected(range(65)), "close -1"]
    ]


def test_small_selection_stays_whole(tmp_path):
    result = invoke(tmp_path, WORK, "test_work.py::test_work[13]")
    assert result.returncode == 0, result.stdout
    assert list(records(tmp_path).values()) == [expected([13])]


@pytest.mark.parametrize("dist", ["loadfile", "loadscope", "loadgroup"])
def test_split_opt_in_does_not_override_affinity(tmp_path, dist):
    source = """
        import pytest

        @pytest.mark.xdist_group(name="together")
        @pytest.mark.parametrize("i", range(65))
        class TestGroup:
            def test_one(self, i, worker_id):
                with open("owners", "a") as log:
                    print(worker_id, file=log)
    """
    result = invoke(tmp_path, source, f"--dist={dist}")
    assert result.returncode == 0, result.stdout
    assert "released" not in result.stdout
    owners = (tmp_path / "owners").read_text().splitlines()
    assert "falling back" not in result.stdout
    assert len(owners) == 65
    assert len(set(owners)) == 1


def test_concurrent_setup_skip_and_teardown_error(tmp_path):
    source = WORK.replace(
        'log("setup", i)',
        'log("setup", i)\n        if i == 2: pytest.skip("no resource")',
    ).replace(
        'log("teardown", i)',
        'log("teardown", i)\n        if i == 35: pytest.fail("cannot close")',
    )
    result = invoke(tmp_path, source, "--junitxml=report.xml")
    assert result.returncode == 1, result.stdout
    assert len(records(tmp_path)) == 2, result.stdout
    assert "cannot close" in result.stdout
    (suite,) = ET.parse(tmp_path / "report.xml").getroot().findall("testsuite")
    assert suite.get("errors") == suite.get("skipped") == "1"
    entries = [entry for log in records(tmp_path).values() for entry in log]
    assert Counter(entries) == Counter(expected(range(65))) - Counter(
        ["call 2", "teardown 2"]
    )


# Inject faults at the real subprocess pipe boundary, leaving collection,
# item setup/execution, serialization and the controller unchanged.
FAULTS = """
import os
from pathlib import Path
from time import sleep

if os.environ.get("PYTEST_BURST_WORKER"):
    from __main__ import Worker

    send = Worker.send
    fault = os.environ["FAULT"]

    def intercept(self, kind, **fields):
        peer = fields.get("task_id") == 1
        if kind == "prepared" and not peer and fault == "ambiguous":
            fields["nodeids"][-1] = fields["nodeids"][0]
        if kind == "released":
            queued = self.config.pluginmanager.get_plugin("session").items
            assert len(queued) == 33
            assert not set(fields["nodeids"]).intersection(i.nodeid for i in queued)
            if fault == "donor_lost":
                os._exit(19)
            if fault == "delay":
                sleep(0.25)
                assert not list(Path().glob("gw*.log"))
            if fault == "stale_task":
                fields["task_id"] += 1
            if fault == "stale_id":
                fields["transfer_id"] += 1
            if fault == "wrong_target":
                fields["recipient"] += 1
            if fault == "wrong_nodes":
                fields["nodeids"].reverse()
            Path("removed").touch()
            if fault == "duplicate":
                send(self, kind, **fields)
        if kind == "prepared" and peer:
            assert Path("removed").exists()
            if fault == "recipient_lost":
                os._exit(23)
            if fault == "edit":
                with Path("test_work.py").open("a") as f:
                    print("# changed after collection", file=f)
            if fault == "early":
                send(self, "collected", task_id=1, nodeids=fields["nodeids"])
        if kind == "collected" and peer and fault == "changed_grant":
            fields["nodeids"].pop()
        if kind == "report" and peer and fields["data"]["when"] == "call":
            if fault == "wrong_index":
                fields["item_index"] += 1
            if fault == "missing_report":
                return
            if fault == "duplicate_report":
                send(self, kind, **fields)
        send(self, kind, **fields)

    Worker.send = intercept
"""


def test_delayed_release_blocks_both_workers(tmp_path):
    result = invoke(tmp_path, WORK, fault="delay")
    assert result.returncode == 0, result.stdout
    assert (tmp_path / "removed").exists()
    assert sorted(map(len, records(tmp_path).values())) == [32 * 3, 33 * 3]


@pytest.mark.parametrize(
    ("fault", "diagnostic"),
    [
        ("donor_lost", "unexpected worker"),
        ("recipient_lost", "unexpected worker"),
        ("duplicate", "duplicate batch acknowledgement"),
        ("ambiguous", "ambiguous batch selection"),
        ("stale_task", "stale or misrouted event"),
        ("stale_id", "unexpected batch release"),
        ("wrong_target", "unexpected batch release"),
        ("wrong_nodes", "collected node IDs differ"),
        ("edit", "test file changed"),
        ("early", "unexpected event before batch start"),
        ("reordered", "recipient collection differs"),
    ],
)
def test_bad_handoff_stops_before_setup(tmp_path, fault, diagnostic):
    # A change outside the transferred suffix must still invalidate the grant.
    source = WORK
    if fault == "reordered":
        source = source.replace(
            "range(65)",
            "([1, 0, *range(2, 65)] if Path('removed').exists() else range(65))",
        )
    result = invoke(tmp_path, source, fault=fault)
    assert result.returncode == 3, result.stdout
    assert diagnostic in result.stdout
    assert "falling back" not in result.stdout
    assert not records(tmp_path)


@pytest.mark.parametrize(
    ("fault", "diagnostic"),
    [
        ("changed_grant", "collection differs from authorized batch"),
        ("wrong_index", "ambiguous or stale item_index"),
        ("missing_report", "expected call"),
        ("duplicate_report", "expected teardown"),
        ("crash", "unexpected worker"),
    ],
)
def test_lost_or_ambiguous_results_never_replay(tmp_path, fault, diagnostic):
    source = (
        WORK
        + """
        if i == 33 and os.environ["FAULT"] == "crash":
            os._exit(17)
    """
    )
    result = invoke(tmp_path, source, fault=fault)
    assert result.returncode == 3, result.stdout
    assert diagnostic in result.stdout
    assert "falling back" not in result.stdout
    entries = [entry for log in records(tmp_path).values() for entry in log]
    assert len(entries) == len(set(entries))
    if fault == "crash":
        assert entries.count("call 33") == 1


# Control the sampling clock and reported costs, not the order in which the
# OS schedules workers. Keep real pytest collection, reports and handoffs.
SAMPLES = """
import itertools
import os
from pathlib import Path

if os.environ.get("PYTEST_BURST_WORKER"):
    import __main__
    __main__.monotonic = itertools.count().__next__
    send = __main__.Worker.send

    def measure(self, kind, **fields):
        if kind == "report":
            report = fields["data"]
            report["duration"] = 1.0 if report["when"] == "call" else 0.0
        if kind == "released":
            Path("removed").write_text(str(len(fields["nodeids"])))
        if kind == "prepared":
            assert Path("removed").is_file()
        send(self, kind, **fields)
        if kind == "done" and self.config.args[0].endswith("test_tiny.py"):
            Path("idle").touch()

    __main__.Worker.send = measure
"""
CHEAP_SAMPLES = SAMPLES.replace("1.0 if report", "0.00001 if report")


TINY = """
    from pathlib import Path
    import time

    def test_tiny(worker_id):
        Path("tiny").write_text(worker_id)
        deadline = time.monotonic() + 10
        while not Path("continue").exists():
            assert time.monotonic() < deadline
            time.sleep(0.01)
"""


def release_peer_at(index):
    return f"""
        if i == {index}:
            import time
            Path("continue").touch()
            deadline = time.monotonic() + 10
            while not Path("idle").exists():
                assert time.monotonic() < deadline
                time.sleep(0.01)
"""


@pytest.mark.parametrize("expensive", [False, True], ids=["cheap", "slow"])
def test_multi_file_opt_in_still_uses_measured_cost(tmp_path, expensive):
    # The eager shortcut applies only to a single file. Make a peer available
    # before the first checkpoint, independent of the host's filesystem speed.
    (tmp_path / "conftest.py").write_text(SAMPLES if expensive else CHEAP_SAMPLES)
    (tmp_path / "test_tiny.py").write_text(dedent(TINY))
    result = invoke(tmp_path, WORK + release_peer_at(0), split="1")
    assert result.returncode == 0, result.stdout
    assert "66 passed" in result.stdout
    logs = records(tmp_path)
    if expensive:
        assert result.stdout.count("released ") == 1, result.stdout
        count = int((tmp_path / "removed").read_text())
        assert 0 < count <= 30  # At least four items ran before the split.
        peer = (tmp_path / "tiny").read_text()
        assert logs.pop(peer) == expected(range(65 - count, 65))
        assert list(logs.values()) == [expected(range(65 - count))]
    else:
        assert "released" not in result.stdout
        assert list(logs.values()) == [expected(range(65))]


# Keep the second worker busy past the first opportunity to steal and
# exercise a selection smaller than the eager shortcut's 64-item minimum.
TAIL = WORK.replace("range(65)", "range(32)") + release_peer_at(4)


@pytest.mark.parametrize("runner", BURST)
@pytest.mark.parametrize("failure", [None, 0, 31])
def test_idle_after_first_checkpoint_takes_only_unstarted_tail(tmp_path, runner, failure):
    (tmp_path / "conftest.py").write_text(SAMPLES)
    (tmp_path / "test_tiny.py").write_text(dedent(TINY))
    source = TAIL + f'        if i == {failure}: pytest.fail("failed item")\n'
    result = invoke(tmp_path, source, "--junitxml=report.xml", runner=runner, split=None)
    assert result.returncode == int(failure is not None), result.stdout
    assert "falling back" not in result.stdout
    assert result.stdout.count("released ") == 1, result.stdout
    count = int((tmp_path / "removed").read_text())
    assert 0 < count <= 12
    logs = records(tmp_path)
    peer = (tmp_path / "tiny").read_text()
    assert logs.pop(peer) == expected(range(32 - count, 32))
    assert list(logs.values()) == [expected(range(32 - count))]
    (suite,) = ET.parse(tmp_path / "report.xml").getroot().findall("testsuite")
    assert suite.get("failures") == str(int(failure is not None))
    assert Counter(c.get("name") for c in suite.findall("testcase")) == Counter(
        ["test_tiny", *(f"test_work[{i}]" for i in range(32))]
    )
    # Both halves share one scheduler assignment. Only the unsplit tiny
    # file may contribute a duration, even if both halves succeeded.
    history = tmp_path / ".pytest_cache/d/pytest-burst/durations.json"
    assert len(json.loads(history.read_bytes())["entries"]) == 1


@pytest.mark.parametrize("reason", ["disabled", "donor", "recipient", "cheap"])
def test_adaptive_vetoes_keep_the_file_local(tmp_path, reason):
    samples = SAMPLES
    source = TAIL
    tiny = TINY
    shared = """
    import pytest

    @pytest.fixture(scope="module")
    def store():
        return object()
    """
    if reason == "donor":
        source += shared
    if reason == "recipient":
        tiny += shared
    if reason == "cheap":
        samples = CHEAP_SAMPLES
        source = "    import time\n    time.sleep(0.1)\n" + source
    (tmp_path / "conftest.py").write_text(samples)
    (tmp_path / "test_tiny.py").write_text(dedent(tiny))
    source += """
    with open("imports", "a") as out:
        print(worker, file=out)
    """
    result = invoke(tmp_path, source, split="0" if reason == "disabled" else None)
    assert result.returncode == 0, result.stdout
    assert "released" not in result.stdout
    assert list(records(tmp_path).values()) == [expected(range(32))]
    assert len((tmp_path / "imports").read_text().splitlines()) == 1


@pytest.mark.parametrize(
    ("fault", "diagnostic"),
    [
        ('fields["completed"] += 1', "invalid batch checkpoint"),
        ('fields["nodeids"].reverse()', "collected node IDs differ"),
        ('os._exit(23)', "unexpected worker"),
    ],
)
def test_adaptive_handoff_fault_never_replays_the_prefix(tmp_path, fault, diagnostic):
    condition = (
        'kind == "checkpoint" and fields["completed"] > 4'
        if "completed" in fault
        else 'kind == "released"'
    )
    samples = SAMPLES.replace(
        '        if kind == "report":',
        f'        if {condition}: {fault}\n        if kind == "report":',
    )
    (tmp_path / "conftest.py").write_text(samples)
    (tmp_path / "test_tiny.py").write_text(dedent(TINY))
    result = invoke(tmp_path, TAIL, split=None)
    assert result.returncode == 3, result.stdout
    assert diagnostic in result.stdout
    assert "falling back" not in result.stdout
    (prefix,) = records(tmp_path).values()
    assert prefix == expected(range(len(prefix) // 3))
    assert 4 <= len(prefix) // 3 < 32


def test_unrelated_worker_can_reach_checkpoints_during_handoff(tmp_path):
    # Force a third worker to need a continuation while the recipient is
    # collecting. Waiting only on the recipient's pipe would deadlock.
    wait = """
    def wait_for(name):
        import time
        deadline = time.monotonic() + 10
        while not Path(name).exists():
            assert time.monotonic() < deadline, name
            time.sleep(0.01)
    """
    samples = SAMPLES.replace(
        '            assert Path("removed").is_file()',
        '            wait_for("side_done")',
    ).replace(
        "        send(self, kind, **fields)",
        """        send(self, kind, **fields)
        if kind == "done" and self.config.args[0].endswith("test_side.py"):
            Path("side_done").touch()""",
    )
    (tmp_path / "conftest.py").write_text(samples + dedent(wait))
    side = """
    from pathlib import Path
    import pytest

    @pytest.mark.parametrize("i", range(12))
    def test_side(i):
        Path("side_ready").touch()
        wait_for("removed")
    """
    (tmp_path / "test_side.py").write_text(dedent(side + wait))
    (tmp_path / "test_tiny.py").write_text(dedent(TINY))
    source = TAIL + '        wait_for("side_ready")\n' + wait
    result = invoke(tmp_path, source, "-n3", split=None)
    assert result.returncode == 0, result.stdout
    assert "45 passed" in result.stdout
    # The third worker finishes during the handoff, then takes its own share.
    assert result.stdout.count("released ") == 2
    assert (tmp_path / "side_done").exists()
    assert Counter(row for log in records(tmp_path).values() for row in log) == Counter(
        expected(range(32))
    )


def test_single_file_split_preserves_previous_whole_duration(tmp_path):
    # Both workers must have sent ready before the short synthetic run can
    # finish. Do not assume which worker collects first.
    samples = SAMPLES.replace(
        "        send(self, kind, **fields)",
        """        send(self, kind, **fields)
        if kind == "ready":
            Path(os.environ["PYTEST_XDIST_WORKER"] + ".ready").touch()""",
    )
    (tmp_path / "conftest.py").write_text(samples)
    source = WORK + """
        if i == 0:
            import time
            deadline = time.monotonic() + 10
            while len(list(Path().glob("gw*.ready"))) < 2:
                assert time.monotonic() < deadline
                time.sleep(0.01)
    """
    result = invoke(tmp_path, source, split="0")
    assert result.returncode == 0, result.stdout
    history = tmp_path / ".pytest_cache/d/pytest-burst/durations.json"
    previous = history.read_bytes()
    for path in [*tmp_path.glob("gw*.ready"), *tmp_path.glob("gw*.log")]:
        path.unlink()

    result = invoke(tmp_path, source, split=None)
    assert result.returncode == 0, result.stdout
    assert "released " in result.stdout
    assert len(records(tmp_path)) == 2
    assert history.read_bytes() == previous


# Hold the first item until every worker can take part, independent of
# how quickly the host starts them.
READY_SAMPLES = SAMPLES.replace(
    "        send(self, kind, **fields)",
    """        send(self, kind, **fields)
        if kind == "ready":
            Path(os.environ["PYTEST_XDIST_WORKER"] + ".ready").touch()""",
)
WIDE = (
    WORK.replace("range(65)", "range(64)")
    + """
        import time
        deadline = time.monotonic() + 10
        while len(list(Path().glob("gw*.ready"))) < COUNT:
            assert time.monotonic() < deadline
            time.sleep(0.01)
"""
)
# Concurrent appends to one shared file can overwrite each other on Windows.
IMPORTS = """
    with open("imports-" + worker, "a") as out:
        print(worker, file=out)
"""


def imports(root):
    return sorted(w for p in root.glob("imports-*") for w in p.read_text().split())


def ranges(root):
    """Check fixture lifetimes and return each worker's items in order."""
    result = {}
    for name, log in records(root).items():
        items = [int(line.split()[1]) for line in log[::3]]
        assert log == expected(items)
        result[name] = items
    return result


@pytest.mark.parametrize("runner", BURST)
@pytest.mark.parametrize("failure", [None, 0, 63])
def test_one_checkpoint_spreads_a_file_across_every_idle_worker(
    tmp_path, runner, failure
):
    (tmp_path / "conftest.py").write_text(READY_SAMPLES)
    source = WIDE.replace("COUNT", "4")
    source += f'        if i == {failure}: pytest.fail("failed item")\n' + IMPORTS
    result = invoke(
        tmp_path, source, "-n4", "--junitxml=report.xml", runner=runner, split=None
    )
    assert result.returncode == int(failure is not None), result.stdout
    assert result.stdout.count("released ") == 3, result.stdout
    # Equal shares of the unstarted items, each in collection order.
    shares = sorted(ranges(tmp_path).values())
    assert [i for share in shares for i in share] == list(range(64))
    completed = len(shares[0]) - len(shares[1])
    assert len(shares) == 4
    assert completed >= 3
    assert max(map(len, shares[1:])) - min(map(len, shares[1:])) <= 1
    assert imports(tmp_path) == ["gw0", "gw1", "gw2", "gw3"]
    (suite,) = ET.parse(tmp_path / "report.xml").getroot().findall("testsuite")
    assert suite.get("tests") == "64"
    assert suite.get("failures") == str(int(failure is not None))
    assert not (tmp_path / ".pytest_cache/d/pytest-burst/durations.json").exists()


def test_worker_idle_after_a_split_joins_the_same_file(tmp_path):
    (tmp_path / "conftest.py").write_text(READY_SAMPLES)
    (tmp_path / "test_tiny.py").write_text(dedent(TINY))
    source = (
        WIDE.replace("COUNT", "3")
        + """
        if Path("removed").exists():
            Path("continue").touch()
            while not Path("idle").exists():
                assert time.monotonic() < deadline
                time.sleep(0.01)
"""
        + IMPORTS
    )
    result = invoke(tmp_path, source, "-n3", split=None)
    assert result.returncode == 0, result.stdout
    assert "65 passed" in result.stdout
    assert result.stdout.count("released ") == 2, result.stdout
    shares = ranges(tmp_path)
    assert (tmp_path / "tiny").read_text() in shares
    assert sorted(i for share in shares.values() for i in share) == list(range(64))
    # No worker collects the file again, even when it runs out of work first.
    assert imports(tmp_path) == ["gw0", "gw1", "gw2"]


def test_one_mismatched_recipient_stops_every_part(tmp_path):
    (tmp_path / "conftest.py").write_text(READY_SAMPLES)
    source = WIDE.replace("COUNT", "4").replace(
        "range(64)",
        "([1, 0, *range(2, 64)] if Path('removed').exists() and "
        "worker == max(p.stem for p in Path().glob('gw*.ready') "
        "if not p.with_suffix('.log').exists()) else range(64))",
    )
    result = invoke(tmp_path, source, "-n4", split=None)
    assert result.returncode == 3, result.stdout
    assert "recipient collection differs" in result.stdout
    assert "falling back" not in result.stdout
    ((_, prefix),) = ranges(tmp_path).items()
    assert prefix == list(range(len(prefix)))
    assert 4 <= len(prefix) < 64
