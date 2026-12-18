"""Exercise module selection through the installed pytest and Burst commands."""

import pytest

from .project import BURST, SERIAL, XDIST, run

SWITCH = "switching from --dist=worksteal to --dist=loadfile"
ITEM = "from probe import record\ndef test_item(request): record(request)"


@pytest.mark.parametrize("runner", [SERIAL, XDIST, *BURST])
def test_package_keeps_startup_anchors_and_filters(tmp_path, runner):
    source = """
        from probe import record
        import pytest

        @pytest.mark.chosen
        def test_selected(request, pytestconfig, value):
            assert value == 42
            assert pytestconfig.option.pyargs
            assert pytestconfig.option.file_or_dir == pytestconfig.args == ["sample_suite"]
            assert pytestconfig.args_source.name == "ARGS"
            record(request)

        def test_filtered():
            assert False
    """
    files = {
        "pytest.ini": "[pytest]\ntestpaths = other\nmarkers = chosen\n",
        "other/conftest.py": "raise AssertionError('unexpected startup conftest')",
        "sample_suite/__init__.py": "",
        "sample_suite/conftest.py": """
            import pytest

            @pytest.fixture
            def value():
                return 42
        """,
        "sample_suite/test_a.py": source,
        "sample_suite/test_b.py": source,
        "sample_suite/test_ignore.py": "raise AssertionError('ignored file imported')",
    }
    result = run(
        tmp_path,
        runner,
        files,
        "--pyargs",
        "sample_suite",
        "--ignore=sample_suite/test_ignore.py",
        "-m",
        "chosen",
    )
    result.check(0, [f"sample_suite/test_{c}.py::test_selected" for c in "ab"])
    if runner != "serial":
        result.check_workers()
    if runner in BURST:
        assert SWITCH in result.output and "--pyargs" in result.output
        assert "falling back" not in result.output


@pytest.mark.parametrize("runner", [SERIAL, *BURST])
def test_ini_pyargs_keeps_literal_testpaths_and_argument_source(tmp_path, runner):
    source = """
        from probe import record

        def test_item(request, pytestconfig):
            assert pytestconfig.option.pyargs
            assert pytestconfig.option.file_or_dir == []
            assert pytestconfig.args_source.name == "TESTPATHS"
            assert pytestconfig.args == pytestconfig.getini("testpaths") == ["unit_a", "unit_b"]
            record(request)
    """
    files = {
        "pytest.ini": """
            [pytest]
            addopts = --pyargs --import-mode=importlib
            pythonpath = src .
            testpaths = unit_a unit_b
        """,
        "src/unit_a.py": source,
        "src/unit_b.py": source,
        "test_default.py": "raise AssertionError('unexpected default collection')",
    }
    result = run(tmp_path, runner, files)
    result.check(0, [f"src/unit_{c}.py::test_item" for c in "ab"])
    if runner in BURST:
        result.check_workers()
        assert SWITCH in result.output and "falling back" not in result.output


@pytest.mark.parametrize("mode", ["loadfile", "loadscope", "loadgroup"])
def test_explicit_placement_keeps_module_selectors(tmp_path, mode):
    files = {
        "cart_suite.py": """
            import pytest
            from probe import record

            class TestCart:
                @pytest.mark.parametrize("n", [1, 2], ids=["red :: blue", "other"])
                def test_buy(self, request, n):
                    assert n == 1
                    record(request)

            def test_other(request):
                record(request)
        """,
    }
    nodes = ["TestCart::test_buy[red :: blue]", "test_other"]
    result = run(
        tmp_path,
        "plugin",
        files,
        "--pyargs",
        f"--dist={mode}",
        *(f"cart_suite::{node}" for node in nodes),
    )
    result.check(0, [f"cart_suite.py::{node}" for node in nodes])
    assert SWITCH not in result.output and "falling back" not in result.output
    if mode == "loadfile":
        assert len({event.worker for event in result.events}) == 1
        assert result.events[0].worker
    else:
        result.check_workers()


@pytest.mark.parametrize(
    ("target", "status", "error", "serial"),
    [
        ("unknown_suite", 4, "module or package not found", True),
        ("bad_suite::test_missing", 4, "not found", False),
        ("broken_suite", 2, "ERROR collecting broken_suite.py", False),
        ("sample_suite::test_missing", 4, "package argument cannot contain", True),
    ],
)
def test_invalid_selection_stops_unrelated_execution(
    tmp_path, target, status, error, serial
):
    files = {
        "good_suite.py": ITEM,
        "bad_suite.py": ITEM,
        "broken_suite.py": "raise RuntimeError('broken module')",
        "sample_suite/__init__.py": "",
    }
    for runner in ("serial", "native"):
        result = run(
            tmp_path / runner,
            runner,
            files,
            "--pyargs",
            "good_suite",
            target,
            trace=True,
        )
        result.check(status, [])
        assert result.output.count(error) == 1
        assert "burst: gw" not in result.output
        if runner == "native":
            assert ("falling back" in result.output) == serial


@pytest.mark.parametrize(
    "target", ["other_suite.test_other", "other_suite/test_other.py"]
)
def test_dotted_and_mixed_targets_stay_serial(tmp_path, target):
    files = {
        "good_suite.py": ITEM,
        "other_suite/__init__.py": "",
        "other_suite/test_other.py": ITEM,
    }
    result = run(tmp_path, "plugin", files, "--pyargs", "good_suite", target)
    result.check(
        0, ["good_suite.py::test_item", "other_suite/test_other.py::test_item"]
    )
    assert "falling back" in result.output and "--pyargs" in result.output
    assert all(event.worker is None for event in result.events)


@pytest.mark.parametrize("runner", BURST)
def test_checkout_cannot_shadow_another_copy(tmp_path, runner):
    # pytest's console script can see library first. Python -m starts with
    # cwd on sys.path. Reproduce both orders without modifying site-packages.
    files = {
        "pytest.ini": "[pytest]\naddopts = --import-mode=importlib\n",
        "conftest.py": """
            import sys
            from pathlib import Path
            sys.path.extend([str(Path.cwd() / "library"), str(Path.cwd())])
        """,
        "library/same_suite/__init__.py": "",
        "library/same_suite/test_library.py": ITEM,
        "same_suite/__init__.py": "",
        "same_suite/test_checkout.py": ITEM,
    }
    result = run(tmp_path, runner, files, "--pyargs", "same_suite", trace=True)
    filename = (
        "library/same_suite/test_library.py"
        if runner == "plugin"
        else "same_suite/test_checkout.py"
    )
    result.check(0, [f"{filename}::test_item"])
    assert "falling back" in result.output and "--pyargs" in result.output
    assert "burst: gw" not in result.output and result.events[0].worker is None


@pytest.mark.parametrize(
    ("conftest", "reason"),
    [
        ("conftest.py", "pytest_addoption"),
        ("src/conftest.py", "--pyargs"),
        ("src/sample_suite/deep/conftest.py", "unloaded conftest"),
    ],
)
def test_resolved_tree_and_startup_hooks_still_require_preflight(
    tmp_path, conftest, reason
):
    files = {
        "pytest.ini": "[pytest]\npythonpath = src\n",
        "src/sample_suite/__init__.py": "",
        "src/sample_suite/deep/test_module.py": ITEM,
        conftest: "def pytest_addoption(parser): pass",
    }
    result = run(tmp_path, "plugin", files, "--pyargs", "sample_suite")
    result.check(0, ["src/sample_suite/deep/test_module.py::test_item"])
    assert "falling back" in result.output and reason in result.output
    assert result.events[0].worker is None


def test_worker_only_import_change_cannot_redirect_collection(tmp_path):
    files = {
        "conftest.py": """
            import os
            import sys
            from pathlib import Path

            if os.getenv("PYTEST_BURST_WORKER"):
                sys.path.insert(0, str(Path.cwd() / "other"))
        """,
        "good_suite.py": ITEM,
        "other/good_suite.py": "from pathlib import Path\nPath('imported').touch()",
    }
    result = run(tmp_path, "native", files, "--pyargs", "good_suite", trace=True)
    result.check(4, [])
    assert result.output.count("--pyargs resolution") == 1
    assert "INTERNALERROR" not in result.output and "burst: gw" not in result.output
    assert not (tmp_path / "imported").exists()


def test_basetemp_cannot_clear_the_resolved_package(tmp_path):
    files = {
        "pytest.ini": "[pytest]\npythonpath = src\n",
        "src/sample_suite/__init__.py": "",
        "src/sample_suite/test_module.py": ITEM,
    }
    result = run(
        tmp_path, "native", files, "--basetemp=src", "--pyargs", "sample_suite"
    )
    result.check(0, ["src/sample_suite/test_module.py::test_item"])
    assert "falling back" in result.output and "--basetemp overlaps" in result.output
    assert result.events[0].worker is None
