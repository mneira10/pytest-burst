"""End-to-end splits with the installed entry points and real pytest workers."""

import subprocess
import xml.etree.ElementTree as ET
from collections import Counter
from textwrap import dedent

import pytest

from .project import BURST, _command


def invoke(root, source, *args, runner="native", split=True, fault=""):
    (root / "test_work.py").write_text(dedent(source), encoding="utf-8")
    command, env = _command(runner, ["-q", *args])
    env["PYTEST_BURST_TRACE"] = "1"
    if split:
        env["PYTEST_BURST_SPLIT"] = "1"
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
@pytest.mark.parametrize("split", [False, True])
def test_same_file_once_with_balanced_fixture_lifetimes(tmp_path, runner, split):
    source = WORK
    if split:
        source += """
        if i in (0, 33):
            from time import monotonic, sleep
            deadline = monotonic() + 10
            while len(list(Path().glob("gw*.log"))) != 2:
                assert monotonic() < deadline, "peer never started setup"
                sleep(0.01)
        """
    result = invoke(tmp_path, source, runner=runner, split=split)
    assert result.returncode == 0, result.stdout
    logs = records(tmp_path)
    history = tmp_path / ".pytest_cache/d/pytest-burst/durations.json"
    assert history.exists() == (not split)
    if split:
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


def test_small_selection_and_multi_file_stream_stay_whole(tmp_path):
    result = invoke(tmp_path, WORK, "test_work.py::test_work[13]")
    assert result.returncode == 0, result.stdout
    assert list(records(tmp_path).values()) == [expected([13])]
    for path in tmp_path.glob("gw*.log"):
        path.unlink()
    (tmp_path / "test_other.py").write_text("def test_other(): pass")
    result = invoke(tmp_path, WORK)
    assert result.returncode == 0, result.stdout
    assert list(records(tmp_path).values()) == [expected(range(65))]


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
