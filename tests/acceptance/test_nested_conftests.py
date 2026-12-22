"""Run nested fixture-only conftests on real workers."""

import pytest

from .project import BURST, run

FIXTURE = """
    import pytest
    from probe import record

    NAME = {name!r}

    @pytest.fixture(scope="session")
    def owner():
        return NAME

    @pytest.fixture(autouse=True)
    def around(request):
        record(request, "setup")
        yield
        record(request, "teardown")
"""

# Each file waits for the other, so a serial run cannot pass.
MEET = """
    from pathlib import Path
    from probe import record, wait_for

    def test_owner(request, owner):
        record(request)
        assert owner == {name!r}
        Path("seen-{name}").touch()
        wait_for(Path("seen-{other}").exists, "no parallel peer")
"""


@pytest.mark.parametrize("runner", BURST)
@pytest.mark.parametrize("dist", ["worksteal", "loadfile"])
def test_same_fixture_names_resolve_per_directory_in_parallel(tmp_path, runner, dist):
    files = {}
    for name, other in (("a", "b"), ("b", "a")):
        files[f"{name}/tests/conftest.py"] = FIXTURE.format(name=name)
        files[f"{name}/tests/test_{name}.py"] = MEET.format(name=name, other=other)
    result = run(tmp_path, runner, files, f"--dist={dist}")
    expected = [f"{name}/tests/test_{name}.py::test_owner" for name in "ab"]
    result.check(0, expected)
    result.check_workers()
    assert "falling back" not in result.output
    for phase in ("setup", "teardown"):
        assert sorted(e.nodeid for e in result.events if e.phase == phase) == expected


def test_fixture_stays_invisible_outside_its_directory(tmp_path):
    item = """
        from probe import record

        def test_item(request, owner):
            record(request)
    """
    files = {
        "a/conftest.py": FIXTURE.format(name="a"),
        "a/test_a.py": item,
        "test_z.py": item,
    }
    serial = run(tmp_path / "serial", "serial", files)
    result = run(tmp_path / "burst", "plugin", files)
    for outcome in (serial, result):
        outcome.check(1, ["a/test_a.py::test_item"])
        assert "fixture 'owner' not found" in outcome.output
        assert "1 passed, 1 error" in outcome.output
    assert "falling back" not in result.output


def test_import_error_in_a_nested_conftest_fails_the_run(tmp_path):
    files = {
        "a/conftest.py": "import missing_burst_module",
        "a/test_a.py": "def test_a(): pass",
        "test_z.py": "def test_z(): pass",
    }
    serial = run(tmp_path / "serial", "serial", files)
    result = run(tmp_path / "burst", "plugin", files)
    assert serial.status == result.status == 2, result.output
    assert "missing_burst_module" in result.output
    assert "INTERNALERROR" not in result.output
    assert "found no collectors" not in result.output
    assert "falling back" not in result.output


def test_nested_hook_still_runs_serially(tmp_path):
    hook = """
        def pytest_collection_modifyitems(items):
            items[:] = [item for item in items if "keep" in item.name]
    """
    item = """
        from probe import record

        def test_{name}(request):
            record(request)
    """
    files = {
        "a/conftest.py": hook,
        "a/test_a.py": item.format(name="keep"),
        "test_z.py": item.format(name="drop"),
    }
    result = run(tmp_path, "native", files)
    result.check(0, ["a/test_a.py::test_keep"])
    assert "falling back" in result.output and "unloaded conftest" in result.output
    assert result.events[0].worker is None
