"""Compare worksteal's collection-hook decisions with serial pytest."""

import xml.etree.ElementTree as ET
from collections import Counter

import pytest

from .project import BURST, run

SWITCH = "switching from --dist=worksteal to --dist=loadfile"
BODY = "from probe import record\ndef test_once(request): record(request)"


def reports(root):
    return Counter(
        (case.get("classname"), case.get("name"), tuple(child.tag for child in case))
        for case in ET.parse(root / "results.xml").findall(".//testcase")
    )


@pytest.mark.parametrize("runner", BURST)
def test_full_selection_and_reports(tmp_path, runner):
    files = {
        "pytest.ini": "[pytest]\ntestpaths = tests\nmarkers = chosen\n",
        "tests/conftest.py": """
            import pytest
            from probe import record

            @pytest.fixture(scope="module", autouse=True)
            def resource(request):
                record(request, "open")
                yield
                record(request, "close")

            @pytest.hookimpl(tryfirst=True)
            def pytest_collection_modifyitems(config, items):
                if any(item.name == "test_trigger" for item in items):
                    drop = [item for item in items if item.name == "test_drop"]
                    assert [i.nodeid for i in drop] == ["tests/test_a.py::test_drop"]
                    items[:] = [item for item in items if item not in drop]
                    config.hook.pytest_deselected(items=drop)
                for item in items:
                    if item.name != "test_unmarked":
                        item.add_marker(pytest.mark.chosen)
                    if item.name == "test_skip":
                        item.add_marker(pytest.mark.skip(reason="by project"))
        """,
        "tests/test_a.py": """
            import pytest
            from probe import record
            def test_drop(request): record(request)
            @pytest.mark.parametrize("n", [1, 2, 3])
            def test_value(request, n): record(request)
            def test_skip(request): record(request)
        """,
        "tests/test_z.py": """
            from probe import record
            def test_trigger(request): record(request)
            def test_fail(request):
                record(request)
                assert False, "selected failure"
            def test_unmarked(request): record(request)
            def test_keyword(request): record(request)
        """,
    }
    args = (
        "--strict-markers",
        "-m",
        "chosen",
        "-k",
        "not keyword",
        "--deselect=tests/test_a.py::test_value[3]",
        "--junitxml=results.xml",
    )
    serial = run(tmp_path / "serial", "serial", files, *args)
    result = run(tmp_path / runner, runner, files, *args)
    expected = [
        "tests/test_a.py::test_value[1]",
        "tests/test_a.py::test_value[2]",
        "tests/test_z.py::test_trigger",
        "tests/test_z.py::test_fail",
    ]
    for outcome in (serial, result):
        outcome.check(1, expected)
        assert "selected failure" in outcome.output
        assert "1 failed" in outcome.output and "1 skipped" in outcome.output
    assert "4 deselected" in serial.output
    assert reports(tmp_path / runner) == reports(tmp_path / "serial")
    assert result.output.count(SWITCH) == 1
    assert "pytest_collection_modifyitems" in result.output
    assert "falling back" not in result.output
    result.check_workers()
    for path in ("tests/test_a.py", "tests/test_z.py"):
        events = [e for e in result.events if e.nodeid.startswith(path)]
        assert len({e.pid for e in events}) == 1
        assert [e.phase for e in events] == ["open", "call", "call", "close"]


@pytest.mark.parametrize(
    ("hook", "source", "args", "status", "message"),
    [
        (
            "config.hook.pytest_deselected(items=items[:]); items.clear()",
            BODY,
            (),
            5,
            None,
        ),
        (
            "items.reverse()",
            "raise ValueError('broken import')",
            (),
            2,
            "ERROR collecting test_z.py",
        ),
        (
            "items.reverse()",
            BODY,
            ("test_a.py", "test_z.py::test_missing"),
            4,
            "test_z.py::test_missing",
        ),
        (
            "raise pytest.UsageError('invalid project selection')",
            BODY,
            (),
            4,
            "invalid project selection",
        ),
    ],
    ids=["empty", "import-error", "bad-selector", "hook-error"],
)
def test_no_execution_before_successful_collection(
    tmp_path, hook, source, args, status, message
):
    files = {
        "conftest.py": f"import pytest\ndef pytest_collection_modifyitems(config, items): {hook}",
        "test_a.py": BODY,
        "test_z.py": source,
    }
    for runner in ("serial", "plugin"):
        result = run(tmp_path / runner, runner, files, *args, trace=True)
        result.check(status, [])
        assert "burst: gw" not in result.output
        assert "falling back" not in result.output
        assert (SWITCH in result.output) == (runner == "plugin")
        if message:
            assert result.output.count(message) == 1


def test_workers_must_agree_after_project_selection(tmp_path):
    files = {
        "conftest.py": """
            def pytest_collection_modifyitems(items):
                items.reverse()
        """,
        "test_a.py": BODY,
        "test_z.py": """
            import os
            import pytest
            from probe import record
            @pytest.mark.parametrize("worker", [os.environ["PYTEST_XDIST_WORKER"]])
            def test_vary(request, worker): record(request)
        """,
    }
    result = run(tmp_path, "native", files, trace=True)
    result.check(3, [])
    assert SWITCH in result.output
    assert "different tests or placement keys" in result.output
    assert "falling back" not in result.output
    assert not any(line.startswith("burst: gw") for line in result.output.splitlines())


@pytest.mark.parametrize(
    ("conftest", "args", "reason"),
    [
        (
            """
            def pytest_addoption(parser):
                parser.addoption("--project", action="store_true")

            def pytest_collection_modifyitems(config, items):
                if config.getoption("--project"):
                    items[:] = [item for item in items if item.path.name != "test_z.py"]
        """,
            ("--project",),
            "conftest.py",
        ),
        (
            """
            from pathlib import Path
            def pytest_collection_modifyitems(items):
                with Path("side-effect").open("a") as f:
                    f.write("once")
                items[:] = [item for item in items if item.path.name != "test_z.py"]
        """,
            (),
            "pytest_collection_modifyitems",
        ),
        (
            """
            def pytest_collection_modifyitems(items):
                items[:] = [item for item in items if item.path.name != "test_z.py"]
        """,
            ("-p", "extra"),
            "unknown pytest plugin extra",
        ),
    ],
    ids=["custom-option", "side-effect", "unknown-plugin"],
)
def test_unsupported_projects_run_once_locally(tmp_path, conftest, args, reason):
    files = {
        "conftest.py": conftest,
        "extra.py": "",
        "test_a.py": BODY,
        "test_z.py": BODY,
    }
    result = run(tmp_path, "native", files, *args, trace=True)
    result.check(0, ["test_a.py::test_once"])
    assert result.events[0].worker is None
    assert "falling back to regular pytest" in result.output and reason in result.output
    assert SWITCH not in result.output and "burst: gw" not in result.output
    if "side-effect" in conftest:
        assert (tmp_path / "side-effect").read_text() == "once"


def test_ignored_initial_conftest_would_be_missing_on_all_workers(tmp_path):
    files = {
        "suite/test_extra/conftest.py": """
            def pytest_collection_modifyitems(items):
                items[:] = [item for item in items if item.path.name != "test_z.py"]
        """,
        "suite/test_a.py": BODY,
        "suite/test_z.py": BODY,
    }
    args = ("suite", "--ignore=suite/test_extra")
    for runner in ("serial", "plugin"):
        result = run(tmp_path / runner, runner, files, *args, trace=True)
        result.check(0, ["suite/test_a.py::test_once"])
        assert result.events[0].worker is None
        assert SWITCH not in result.output and "burst: gw" not in result.output
        if runner == "plugin":
            assert "worker startup may omit collection hook" in result.output
