"""Module examples through the installed pytest and Burst commands."""

import xml.etree.ElementTree as ET
from collections import Counter
from textwrap import dedent

import pytest

from .project import BURST, run

SWITCH = "switching from --dist=worksteal to --dist=loadfile"
EXAMPLE = '''"""
>>> record(getfixture("request"))
"""
from probe import record
'''


def reports(root):
    return Counter(
        (case.get("classname"), case.get("name"), tuple(child.tag for child in case))
        for case in ET.parse(root / "results.xml").findall(".//testcase")
    )


@pytest.mark.parametrize("runner", BURST)
def test_discovery_outside_python_files_and_mixed_module(tmp_path, runner):
    files = {
        "pytest.ini": """
            [pytest]
            testpaths = lib
            python_files = spec_*.py
            addopts = --doctest-modules --ignore=lib/ignored.py
            doctest_optionflags = NORMALIZE_WHITESPACE
        """,
        "conftest.py": """
            import pytest
            from probe import record

            @pytest.fixture(autouse=True)
            def namespace(doctest_namespace):
                doctest_namespace["observe"] = record

            @pytest.fixture
            def greeting():
                return "hello   world"
        """,
        "lib/__init__.py": "",
        "lib/example.py": '''
            def greet():
                """
                >>> observe(getfixture("request"))
                >>> print(getfixture("greeting"))
                hello world
                """

            def omitted():
                """>>> assert False"""

            def test_outside_pattern():
                assert False
        ''',
        "lib/spec_mixed.py": EXAMPLE
        + dedent("""
            def test_regular(request):
                record(request)
            def optional():
                '''>>> assert False  # doctest: +SKIP'''
        """),
        "lib/ignored.py": "raise AssertionError('ignored')",
        "lib/__main__.py": "raise AssertionError('entry point')",
        "lib/setup.py": "raise AssertionError('setuptools')",
        "outside.py": "raise AssertionError('outside testpaths')",
    }
    expected = [
        "lib/example.py::lib.example.greet",
        "lib/spec_mixed.py::lib.spec_mixed",
        "lib/spec_mixed.py::test_regular",
    ]
    args = ("-k", "not omitted", "-rs", "--junitxml=results.xml")
    serial = run(tmp_path / "serial", "serial", files, *args)
    result = run(tmp_path / runner, runner, files, *args)
    for outcome in (serial, result):
        outcome.check(0, expected)
        assert "3 passed" in outcome.output and "1 skipped" in outcome.output
        assert "all tests skipped by +SKIP option" in outcome.output
    assert reports(tmp_path / runner) == reports(tmp_path / "serial")
    result.check_workers()
    assert len({e.pid for e in result.events if "spec_mixed" in e.nodeid}) == 1
    assert result.output.count(SWITCH) == 1 and "--doctest-modules" in result.output
    assert "falling back" not in result.output


@pytest.mark.parametrize("mode", ["loadfile", "loadscope", "loadgroup"])
def test_explicit_placement_and_selectors(tmp_path, mode):
    files = {
        "left.py": EXAMPLE
        + dedent("""
            def test_regular(request): record(request)
            def test_other(): assert False
        """),
        "right.py": EXAMPLE,
        "unselected.py": "raise AssertionError('unselected sibling')",
    }
    if mode == "loadgroup":
        files["conftest.py"] = """
            import pytest
            def pytest_collection_modifyitems(items):
                for item in items:
                    if isinstance(item, pytest.DoctestItem):
                        item.add_marker(pytest.mark.xdist_group("examples"))
        """
    targets = ["left.py::left", "right.py::right", "left.py::test_regular"]
    result = run(
        tmp_path, "native", files, "--doctest-modules", f"--dist={mode}", *targets
    )
    result.check(0, targets)
    result.check_workers()
    assert SWITCH not in result.output and "falling back" not in result.output
    owners = {e.nodeid: e.worker for e in result.events}
    assert (owners[targets[0]] == owners[targets[1]]) == (mode == "loadgroup")
    assert (owners[targets[0]] == owners[targets[2]]) == (mode != "loadgroup")


@pytest.mark.parametrize("runner", BURST)
def test_failure_diagnostics_and_effective_options(tmp_path, runner):
    files = {
        "pytest.ini": "[pytest]\naddopts = --doctest-continue-on-failure --doctest-report=none",
        "broken.py": '''
            """
            >>> record(getfixture("request"))
            >>> print("actual")
            expected
            >>> raise ValueError("second failure")
            """
            from probe import record
        ''',
        "passing.py": EXAMPLE,
    }
    args = ("--doctest-modules", "--doctest-report=ndiff", "--junitxml=results.xml")
    result = run(tmp_path, runner, files, *args)
    result.check(1, ["broken.py::broken", "passing.py::passing"])
    result.check_workers()
    failure = ET.parse(tmp_path / "results.xml").find(".//failure")
    assert failure is not None
    for message in (
        ">>> print",
        "- expected",
        "+ actual",
        "DocTestFailure",
        "ValueError: second failure",
    ):
        assert message in result.output and message in failure.text
    assert "1 failed, 1 passed" in result.output


def test_module_example_and_function_with_same_nodeid(tmp_path):
    # A module docstring takes the import name, which is also a valid
    # function name. Each occurrence needs its own call and report.
    files = {
        "test_same.py": EXAMPLE
        + dedent("""
            def test_same(request):
                record(request)
                assert False, "ordinary function"
        """),
    }
    result = run(
        tmp_path, "plugin", files, "--doctest-modules", "--junitxml=results.xml"
    )
    result.check(1, ["test_same.py::test_same"] * 2)
    assert all(e.worker for e in result.events)
    assert (
        "1 failed, 1 passed" in result.output and "ordinary function" in result.output
    )
    assert reports(tmp_path) == {
        ("test_same", "test_same", ()): 1,
        ("test_same", "test_same", ("failure",)): 1,
    }


@pytest.mark.parametrize("ignore", [False, True])
def test_each_real_collector_reports_once_before_execution(tmp_path, ignore):
    # Both collectors see test_*.py, but only DoctestModule sees helper.py.
    # Ignoring its import error must leave the normal Module error intact.
    files = {
        "early.py": EXAMPLE,
        "test_broken.py": "import missing_doctest_dependency",
        "helper.py": "import missing_doctest_dependency",
        "test_skip.py": "import pytest; pytest.skip('optional', allow_module_level=True)",
    }
    args = ["--doctest-modules", "--junitxml=results.xml"]
    if ignore:
        args.append("--doctest-ignore-import-errors")
    for runner in ("serial", "plugin"):
        result = run(tmp_path / runner, runner, files, *args, trace=True)
        result.check(2, [])
        assert "burst: gw" not in result.output and "falling back" not in result.output
        assert (SWITCH in result.output) == (runner == "plugin")
        assert result.output.count("ERROR collecting test_broken.py") == (
            1 if ignore else 2
        )
        assert "No module named 'missing_doctest_dependency'" in result.output
        assert (
            "4 skipped, 1 error" if ignore else "2 skipped, 3 errors"
        ) in result.output
    assert reports(tmp_path / "plugin") == reports(tmp_path / "serial")


@pytest.mark.parametrize(
    ("args", "status"),
    [(("-k", "absent"), 5), (("early.py", "other.py::missing"), 4)],
)
def test_empty_or_invalid_selection(tmp_path, args, status):
    files = {"early.py": EXAMPLE, "other.py": EXAMPLE}
    result = run(tmp_path, "plugin", files, "--doctest-modules", *args, trace=True)
    result.check(status, [])
    assert SWITCH in result.output and "burst: gw" not in result.output
    if status == 4:
        assert result.output.count("other.py::missing") == 1


@pytest.mark.parametrize(
    ("extra", "args", "reason"),
    [
        ({"test_notes.txt": ">>> 1\n1"}, (), "possible doctest"),
        (
            {"notes.rst": ">>> 1\n1"},
            ("lib.py", "notes.rst"),
            "unsupported collection target",
        ),
        ({"notes.md": ">>> 1\n1"}, ("--doctest-glob=*.md",), "--doctest-glob"),
        ({}, ("-x",), "--maxfail"),
        (
            {"conftest.py": "def pytest_collect_file(file_path): pass"},
            (),
            "pytest_collect_file",
        ),
        (
            {"conftest.py": "def __getattr__(name): raise AttributeError(name)"},
            (),
            "dynamic conftest",
        ),
        ({"pkg/conftest.py": ""}, (), "unloaded conftest"),
        ({"tests/conftest.py": ""}, ("lib.py",), "unloaded worker conftest"),
    ],
)
def test_unsupported_collection_stays_serial(tmp_path, extra, args, reason):
    files = {"lib.py": EXAMPLE, **extra}
    result = run(tmp_path, "native", files, "--doctest-modules", *args, trace=True)
    result.check(0, ["lib.py::lib"])
    assert result.events[0].worker is None
    assert "falling back" in result.output and reason in result.output
    assert SWITCH not in result.output and "burst: gw" not in result.output


def test_import_registering_a_collector_stops_before_dispatch(tmp_path):
    files = {
        "lib.py": EXAMPLE + "pytest_plugins = ['late']",
        "late.py": "def pytest_collect_file(file_path): pass",
        "other.py": EXAMPLE,
    }
    result = run(tmp_path, "plugin", files, "--doctest-modules", trace=True)
    result.check(4, [])
    assert "custom collector" in result.output and "-n 0" in result.output
    assert "burst: gw" not in result.output and "falling back" not in result.output
