"""Grouped CLI selections against real pytest, xdist and both Burst launchers."""

import xml.etree.ElementTree as ET
from collections import Counter
from importlib.metadata import version

import pytest

from .project import BURST, SERIAL, XDIST, run

RUNNERS = [SERIAL, XDIST, *BURST]
SOURCE = """
    import os
    from pathlib import Path
    import pytest
    from probe import record, wait_for

    @pytest.fixture(scope="module", autouse=True)
    def resource(request):
        record(request, "open")
        yield
        record(request, "close")

    class TestCart:
        @pytest.mark.chosen
        @pytest.mark.parametrize("x", [1, 2, 3], ids=["red::[1]", "blue sky", "unused"])
        def test_buy(self, request, x):
            record(request)
            assert x != 3
            worker = os.environ.get("PYTEST_XDIST_WORKER")
            if worker and Path("barrier").exists():
                Path(worker).touch()
                wait_for(lambda: Path("gw0").exists() and Path("gw1").exists(),
                         "second worker never started")

        def test_fail(self, request):
            record(request)
            print("captured failure")
            assert 2 == 3

    def test_skip(request):
        record(request)
        pytest.skip("offline")

    def test_other(request):
        record(request)
"""
FILES = {
    "pytest.ini": "[pytest]\nmarkers = chosen\naddopts = --strict-markers\n",
    "test_a.py": SOURCE,
    "test_b.py": SOURCE,
}
BUY = "test_a.py::TestCart::test_buy"
RED = BUY + "[red::[1]]"
BLUE = BUY + "[blue sky]"
FAIL = "test_a.py::TestCart::test_fail"
SKIP = "test_a.py::test_skip"
OTHER = "test_a.py::test_other"


@pytest.mark.parametrize("runner", RUNNERS)
def test_interleaved_groups_overlap_execution_and_preserve_parameters(tmp_path, runner):
    expected = [
        BLUE,
        RED.replace("test_a", "test_b"),
        RED,
        BLUE.replace("test_a", "test_b"),
    ]
    result = run(
        tmp_path,
        runner,
        {**FILES, "barrier": ""},
        expected[0],
        expected[1],
        "./" + expected[2],
        expected[3],
        "--ignore=test_a.py",
        "--junitxml=results.xml",
        trace=True,
    )
    result.check(0, expected)
    assert "4 passed" in result.output
    assert "falling back" not in result.output
    if runner != "serial":
        result.check_workers()
    if runner in BURST:
        for file in ("test_a.py", "test_b.py"):
            events = [e for e in result.events if e.nodeid.startswith(file)]
            assert len({e.pid for e in events}) == 1
            assert [e.phase for e in events] == ["open", "call", "call", "close"]
            assert [e.nodeid for e in events if e.phase == "call"] == [
                node for node in expected if node.startswith(file)
            ]
    cases = ET.parse(tmp_path / "results.xml").findall(".//testcase")
    assert Counter(case.get("name") for case in cases) == Counter(
        ["test_buy[blue sky]", "test_buy[red::[1]]"] * 2
    )


@pytest.mark.parametrize("runner", [XDIST, *BURST])
@pytest.mark.parametrize("mode", ["loadscope", "loadgroup"])
def test_one_file_can_still_use_two_placement_workers(tmp_path, runner, mode):
    result = run(tmp_path, runner, FILES, f"--dist={mode}", BLUE, OTHER)
    result.check(0, [BLUE, OTHER])
    result.check_workers()
    assert "falling back" not in result.output


@pytest.mark.parametrize("runner", RUNNERS)
@pytest.mark.parametrize(
    ("options", "expected", "status"),
    [
        (("-k", "not blue", "-m", "chosen", "--deselect=" + RED), [], 5),
        (("-m", "chosen", "--deselect=" + BLUE), [RED], 0),
        (("-k", "not blue", "--deselect=" + OTHER), [RED, SKIP, FAIL], 1),
    ],
)
def test_grouped_deselection_and_reporting(tmp_path, runner, options, expected, status):
    result = run(
        tmp_path,
        runner,
        FILES,
        RED,
        BLUE,
        SKIP,
        OTHER,
        FAIL,
        *options,
        "--junitxml=results.xml",
    )
    result.check(status, expected)
    assert "falling back" not in result.output
    if runner != "serial":
        assert all(e.worker for e in result.events)
    (suite,) = ET.parse(tmp_path / "results.xml").getroot().findall("testsuite")
    assert int(suite.get("tests")) == len(expected)
    if status == 1:
        for message in ("1 failed", "1 passed", "1 skipped", "captured failure"):
            assert message in result.output
        assert suite.get("failures") == suite.get("skipped") == "1"
        assert "assert 2 == 3" in suite.find(".//failure").text


@pytest.mark.parametrize("runner", RUNNERS)
@pytest.mark.parametrize("broken", [False, True], ids=["missing", "import"])
def test_invalid_group_prevents_even_unrelated_execution(tmp_path, runner, broken):
    files = {
        **FILES,
        "test_b.py": "from probe import record\ndef test_ok(request): record(request)",
    }
    if broken:
        files["test_a.py"] = "raise ValueError('broken selector module')"
    missing = "test_a.py::test_missing"
    result = run(tmp_path, runner, files, "test_b.py", RED, missing, trace=True)
    if runner == "xdist" and tuple(map(int, version("pytest-xdist").split(".")[:2])) < (
        3,
        9,
    ):
        # Older xdist loses the worker UsageError. Keep serial pytest as
        # Burst's oracle even when the installed xdist reports an empty run.
        result.check(1 if broken else 5, [])
        return
    result.check(4, [])
    assert "falling back" not in result.output
    assert "burst: gw" not in result.output
    assert "coordinator returned" not in result.output
    assert result.output.count(missing) == 1
    if broken:
        assert "ValueError: broken selector module" in result.output
    else:
        assert "not found" in result.output


def test_refreshed_directory_report_keeps_selector_error_status(tmp_path):
    # Pytest may emit the same import failure a second time when the bare
    # file between two node IDs forces it to rebuild the parent collector.
    files = {
        "test_a.py": "raise ValueError('broken selector module')",
        "test_b.py": "from probe import record\ndef test_ok(request): record(request)",
    }
    result = run(tmp_path, "native", files, RED, "test_b.py", BLUE, trace=True)
    result.check(4, [])
    assert "ValueError: broken selector module" in result.output
    assert "burst: gw" not in result.output
    assert "duplicate collection report" not in result.output


@pytest.mark.parametrize("runner", [XDIST, "plugin"])
@pytest.mark.parametrize(
    "args",
    [
        (RED, "./" + RED),
        (RED, BUY),
        ("test_a.py::TestCart", BLUE),
        ("test_a.py", BLUE),
        ("--keep-duplicates", "test_a.py", "test_a.py"),
    ],
)
def test_ambiguous_selection_keeps_installed_pytests_multiplicity(
    tmp_path, runner, args
):
    # pytest 8 and 9 treat a class plus a method differently. Compare the
    # actual calls, including repetitions, to this interpreter's serial run.
    files = {
        "test_a.py": """
            import pytest
            from probe import record

            class TestCart:
                @pytest.mark.parametrize("x", [1, 2], ids=["red::[1]", "blue sky"])
                def test_buy(self, request, x): record(request)
        """
    }
    serial = run(tmp_path / "serial", "serial", files, *args)
    assert serial.status == 0, serial.output
    result = run(tmp_path / runner, runner, files, *args, trace=True)
    result.check(0, [e.nodeid for e in serial.events])
    if runner in BURST:
        assert "falling back to regular pytest" in result.output
        assert "burst: gw" not in result.output
        assert all(e.worker is None for e in result.events)


@pytest.mark.parametrize("mode", ["worksteal", "loadfile", "loadscope", "loadgroup"])
def test_grouped_hook_sees_complete_ordered_selection(tmp_path, mode):
    second = RED.replace("test_a", "test_b")
    paths = [BLUE, second, FAIL, RED]
    hook = f"""
        def pytest_collection_modifyitems(config, items):
            assert [item.nodeid for item in items] == {paths!r}
            config.hook.pytest_deselected(items=[items.pop(2)])
    """
    result = run(
        tmp_path,
        "native",
        {**FILES, "conftest.py": hook},
        f"--dist={mode}",
        *paths,
        trace=True,
    )
    result.check(0, [BLUE, second, RED])
    if mode == "worksteal":
        assert "falling back" in result.output
        assert "--dist=loadfile" in result.output
        assert "burst: gw" not in result.output
        assert all(e.worker is None for e in result.events)
    else:
        result.check_workers()
        assert "falling back" not in result.output
