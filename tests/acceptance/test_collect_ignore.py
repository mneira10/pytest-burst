"""Compare conftest exclusions with serial pytest using installed workers."""

import sys

import pytest

from .project import BURST, run

ITEM = "from probe import record\ndef test_item(request): record(request)"
POISON = "raise AssertionError('ignored child imported')"
SWITCH = "switching from --dist=worksteal to --dist=loadfile"


@pytest.mark.parametrize("runner", BURST)
def test_version_guarded_exclusion_from_testpaths(tmp_path, runner):
    strict = "strict = true" if pytest.version_tuple[0] >= 9 else ""
    files = {
        "pyproject.toml": f"""
            [tool.pytest.ini_options]
            testpaths = ["tests"]
            addopts = ["-ra", "--import-mode=importlib"]
            pythonpath = ["."]
            {strict}
        """,
        "support/__init__.py": "",
        "support/compat.py": """
            import sys
            HAS_FEATURE = sys.version_info[:2] >= (3, 14)
        """,
        "tests/conftest.py": """
            from support.compat import HAS_FEATURE

            collect_ignore = []
            if not HAS_FEATURE:
                collect_ignore.extend(["test_feature.py"])
        """,
        "tests/test_a.py": ITEM,
        "tests/test_b.py": ITEM,
        "tests/test_feature.py": ITEM if sys.version_info >= (3, 14) else POISON,
    }
    serial = run(tmp_path / "serial", "serial", files)
    result = run(tmp_path / runner, runner, files)
    expected = ["tests/test_a.py::test_item", "tests/test_b.py::test_item"]
    if sys.version_info >= (3, 14):
        expected.append("tests/test_feature.py::test_item")
    serial.check(0, expected)
    result.check(0, expected)
    result.check_workers()
    assert result.output.count(SWITCH) == 1
    assert "collect_ignore" in result.output and "falling back" not in result.output


def test_nearest_loaded_list_controls_discovered_children(tmp_path):
    files = {
        "conftest.py": """
            collect_ignore = ["test_same.py", "tests/test_same.py", "test_empty/test_keep.py"]
        """,
        "test_same.py": POISON,
        "tests/conftest.py": """
            import sys
            collect_ignore = ["skip", "nested/test_drop.py"]
            if sys.version_info < (4, 0):
                collect_ignore.append("test_drop.py")
        """,
        "tests/test_same.py": ITEM,
        "tests/test_drop.py": POISON,
        "tests/nested/test_drop.py": POISON,
        "tests/skip/conftest.py": POISON,
        "test_empty/conftest.py": "collect_ignore = []",
        "test_empty/test_keep.py": ITEM,
    }
    expected = ["tests/test_same.py::test_item", "test_empty/test_keep.py::test_item"]
    run(tmp_path / "serial", "serial", files).check(0, expected)
    result = run(tmp_path / "burst", "plugin", files)
    result.check(0, expected)
    result.check_workers()
    assert SWITCH in result.output and "falling back" not in result.output


@pytest.mark.parametrize("mode", ["worksteal", "loadfile", "loadscope", "loadgroup"])
def test_explicit_files_nodes_and_directories_bypass_project_ignores(tmp_path, mode):
    # A single optimized parent report can serve all three arguments.
    files = {
        "conftest.py": """
            collect_ignore = ["test_a.py", "test_b.py", "pkg", "pkg/test_drop.py"]
        """,
        "test_a.py": ITEM,
        "test_b.py": ITEM + "\ndef test_other(): assert False",
        "pkg/__init__.py": "",
        "pkg/test_keep.py": ITEM,
        "pkg/test_drop.py": POISON,
        "pkg/test_cli.py": POISON,
    }
    args = ("--ignore=pkg/test_cli.py", "test_a.py", "test_b.py::test_item", "pkg")
    serial = run(tmp_path / "serial", "serial", files, *args)
    result = run(tmp_path / "burst", "native", files, f"--dist={mode}", *args)
    expected = [
        "test_a.py::test_item",
        "test_b.py::test_item",
        "pkg/test_keep.py::test_item",
    ]
    serial.check(0, expected)
    result.check(0, expected)
    result.check_workers()
    assert (SWITCH in result.output) == (mode == "worksteal")
    assert "falling back" not in result.output


@pytest.mark.parametrize(
    ("location", "source", "args", "reason"),
    [
        (
            "suite/conftest.py",
            "collect_ignore = ['test_drop.py']",
            ("suite",),
            "worker startup",
        ),
        (
            "conftest.py",
            """
                import os
                collect_ignore = []
                if not os.getenv("PYTEST_BURST_WORKER"):
                    collect_ignore.append("suite/test_drop.py")
            """,
            (),
            "collect_ignore",
        ),
    ],
)
def test_ambiguous_exclusions_stay_serial(tmp_path, location, source, args, reason):
    files = {
        location: source,
        "suite/test_drop.py": POISON,
        "suite/test_keep.py": ITEM,
    }
    result = run(tmp_path, "plugin", files, *args, trace=True)
    result.check(0, ["suite/test_keep.py::test_item"])
    assert result.events[0].worker is None
    assert "falling back" in result.output and reason in result.output
    assert SWITCH not in result.output and "burst: gw" not in result.output


def test_local_module_could_shadow_imported_flag_in_workers(tmp_path):
    # The pytest console script can load an installed package before seeing
    # the project root. A python -m worker already has cwd on sys.path.
    files = {
        "pytest.ini": "[pytest]\naddopts = --import-mode=importlib",
        "conftest.py": """
            import sys
            sys.path.append("library")
            from compat import ENABLED

            collect_ignore = []
            if not ENABLED:
                collect_ignore.append("test_keep.py")
        """,
        "library/compat.py": "import sys\nENABLED = sys.version_info[:2] >= (3, 10)",
        "compat.py": "ENABLED = False",
        "test_keep.py": "def test_keep(): pass",
    }
    result = run(tmp_path, "plugin", files, trace=True)
    assert result.status == 0, result.output
    assert "falling back" in result.output and "collect_ignore" in result.output
    assert SWITCH not in result.output and "burst: gw" not in result.output
