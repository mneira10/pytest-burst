"""Compare public pytest behavior against the same small projects and oracles."""

import xml.etree.ElementTree as ET

import pytest

from .project import BURST, SERIAL, XDIST, run


@pytest.mark.parametrize("runner", [SERIAL, XDIST, *BURST])
@pytest.mark.parametrize("failing", [False, True], ids=["pass", "fail"])
def test_outcomes(tmp_path, runner, failing):
    files = {
        "test_results.py": """
            import pytest
            from probe import record

            def test_pass(request):
                record(request)

            def test_skip(request):
                record(request)
                pytest.skip("unavailable")

            def test_expected(request):
                record(request)
                pytest.xfail("known issue")
        """,
    }
    names = ["test_pass", "test_skip", "test_expected"]
    expected = [f"test_results.py::{name}" for name in names]
    if failing:
        files["test_failure.py"] = """
            from probe import record

            def test_failure(request):
                record(request)
                print("captured from failing test")
                value = 42
                assert value == 17
        """
        expected.append("test_failure.py::test_failure")
    result = run(tmp_path, runner, files)
    result.check(1 if failing else 0, expected)
    if runner in BURST:
        assert all(e.worker for e in result.events)
    for outcome in ("1 passed", "1 skipped", "1 xfailed"):
        assert outcome in result.output
    if failing:
        for detail in (
            "1 failed",
            "test_failure.py::test_failure",
            "assert 42 == 17",
            "captured from failing test",
        ):
            assert detail in result.output


@pytest.mark.parametrize("runner", [SERIAL, *BURST])
def test_comparison_details(tmp_path, runner, monkeypatch):
    # Pytest shows full diffs on CI even if the worker lost -vv.
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("BUILD_NUMBER", raising=False)
    files = {
        "comparisons.py": """
            def pytest_assertrepr_compare(op, left, right):
                if op == "==" and left == "red":
                    return ["color mismatch", f"expected {right}, got {left}"]
        """,
        "test_compare.py": """
            from probe import record
            pytest_plugins = ["comparisons"]

            def test_diff(request):
                record(request)
                print("captured during comparison")
                actual = [1, 2, 3]
                assert actual == [1, 4, 3]

            def test_custom(request):
                record(request)
                assert "red" == "blue"
        """,
    }
    result = run(tmp_path, runner, files, "-vv", "--tb=short")
    result.check(1, ["test_compare.py::test_diff", "test_compare.py::test_custom"])
    if runner in BURST:
        assert all(event.worker for event in result.events)
        assert "falling back" not in result.output
    assert "At index 1 diff: 2 != 4" in result.output
    assert "Full diff:" in result.output
    assert "assert color mismatch" in result.output
    assert "expected blue, got red" in result.output
    assert "get_terminal_writer" not in result.output
    for detail in (
        "test session starts",
        "Captured stdout call",
        "captured during comparison",
        "short test summary info",
        "2 failed",
    ):
        assert result.output.count(detail) == 1


@pytest.mark.parametrize("runner", [SERIAL, *BURST])
def test_session_fixture_survives_file_boundaries(tmp_path, runner):
    files = {
        "conftest.py": """
            import pytest
            from probe import record

            @pytest.fixture(scope="session")
            def store(request):
                record(request, "open")
                yield
                record(request, "close")
        """,
    }
    for i in range(3):
        files[f"test_part_{i}.py"] = """
            from probe import record

            def test_part(request, store):
                record(request)
        """
    result = run(tmp_path, runner, files)
    result.check(0, [f"test_part_{i}.py::test_part" for i in range(3)])
    if runner in BURST:
        assert all(e.worker for e in result.events)
    pids = {e.pid for e in result.events}
    assert len(pids) <= 2
    for pid in pids:
        phases = [e.phase for e in result.events if e.pid == pid]
        assert phases[0] == "open"
        assert set(phases[1:-1]) == {"call"}
        assert phases[-1] == "close"


@pytest.mark.parametrize("runner", [SERIAL, *BURST])
def test_package_parent_and_conftest_teardown(tmp_path, runner):
    files = {
        "pytest.ini": "[pytest]\ntestpaths = suite/pkg\n",
        "suite/pkg/__init__.py": "value = 42",
        "suite/pkg/conftest.py": """
            import pytest
            from probe import record

            @pytest.fixture(scope="package")
            def resource(request):
                assert type(request.node) is pytest.Package
                assert type(request.node.parent) is pytest.Dir
                record(request, "open")
                yield request.node
                record(request, "close")
        """,
    }
    expected = []
    for i in range(3):
        path = f"suite/pkg/test_{i}.py"
        files[path] = """
            from . import value
            from probe import record

            def test_package(request, resource):
                record(request)
                assert request.node.parent.parent is resource
                assert value == 42
        """
        expected.append(f"{path}::test_package")
    result = run(tmp_path, runner, files)
    result.check(0, expected)
    if runner in BURST:
        assert all(event.worker for event in result.events)
    # Worksteal tears down package scope at each file boundary.
    for pid in {event.pid for event in result.events}:
        phases = [e.phase for e in result.events if e.pid == pid]
        if runner == "serial":
            assert phases == ["open", "call", "call", "call", "close"]
        else:
            assert phases == ["open", "call", "close"] * phases.count("call")


@pytest.mark.parametrize("runner", [SERIAL, *BURST])
def test_fail_fast_runs_finalizer(tmp_path, runner):
    files = {
        "pytest.ini": "[pytest]\naddopts = --maxfail=250\n",
        "test_stop.py": """
            import pytest
            from probe import record

            @pytest.fixture
            def resource(request):
                yield
                record(request, "teardown")

            def test_fail(request, resource):
                record(request)
                pytest.fail("stop here")

            def test_unreached(request):
                record(request)
        """,
    }
    result = run(tmp_path, runner, files, "-x", trace=True)
    result.check(1, ["test_stop.py::test_fail"])
    assert [e.phase for e in result.events] == ["call", "teardown"]
    assert "stop here" in result.output
    if runner in BURST:
        assert "falling back to regular pytest" in result.output
        assert "--maxfail=1" in result.output
        assert "burst: gw" not in result.output
        assert all(e.worker is None for e in result.events)


@pytest.mark.parametrize("runner", [SERIAL, *BURST])
def test_failure_limit_counts_call_and_teardown_separately(tmp_path, runner):
    files = {
        "pyproject.toml": '[tool.pytest.ini_options]\naddopts = "--maxfail=2"\n',
        "test_stop.py": """
            import pytest
            from probe import record

            @pytest.fixture
            def resource(request):
                record(request, "setup")
                yield
                record(request, "teardown")
                pytest.fail("cleanup failed")

            @pytest.mark.parametrize("case", [0, 1])
            def test_fail(request, resource, case):
                record(request)
                pytest.fail("call failed")
        """,
    }
    result = run(tmp_path, runner, files, "--junitxml=report.xml", trace=True)
    result.check(1, ["test_stop.py::test_fail[0]"])
    assert [e.phase for e in result.events] == ["setup", "call", "teardown"]
    assert all(e.worker is None for e in result.events)
    assert "stopping after 2 failures" in result.output
    if runner in BURST:
        assert "--maxfail=2" in result.output
        assert "burst: gw" not in result.output
    suite = ET.parse(tmp_path / "report.xml").find("testsuite")
    assert suite.get("failures") == suite.get("errors") == "1"
    assert "call failed" in suite.find(".//failure").text
    assert "cleanup failed" in suite.find(".//error").text


@pytest.mark.parametrize("runner", [XDIST, *BURST])
@pytest.mark.parametrize(
    ("addopts", "args"),
    [("", ()), ("-x", ("--maxfail=0",))],
    ids=["omitted", "override-x"],
)
def test_failure_limit_preserves_generated_ids(tmp_path, runner, addopts, args):
    source = """
        import os
        from pathlib import Path
        from probe import record, wait_for

        def pytest_generate_tests(metafunc):
            metafunc.parametrize("limit", [metafunc.config.getoption("maxfail")])

        def test_limit(request, limit):
            record(request)
            worker = os.environ.get("PYTEST_XDIST_WORKER")
            if worker:
                Path(worker).touch()
                wait_for(lambda: Path("gw0").exists() and Path("gw1").exists(),
                         "both workers must start")
    """
    files = {
        "pytest.ini": f"[pytest]\naddopts = {addopts}\n",
        "test_a.py": source,
        "test_b.py": source,
    }

    # The default for an omitted limit differs across pytest versions.
    serial = run(tmp_path / "serial", "serial", files, *args)
    assert serial.status == 0 and len(serial.events) == 2, serial.output
    result = run(tmp_path / runner, runner, files, *args)
    result.check(0, [event.nodeid for event in serial.events])
    result.check_workers()
    assert "falling back" not in result.output


@pytest.mark.parametrize("runner", [SERIAL, XDIST, *BURST])
@pytest.mark.parametrize("override", [False, True])
def test_effective_failure_limit(tmp_path, runner, override):
    files = {
        "pytest.ini": "[pytest]\naddopts = --maxfail=2\n",
        "test_limit.py": """
            import pytest
            from probe import record

            @pytest.mark.parametrize("i", range(6))
            def test_fail(request, i):
                record(request)
                pytest.fail("counted failure")
        """,
    }
    args = ("--maxfail=0",) if override else ()
    result = run(tmp_path, runner, files, *args, trace=True)
    nodes = [f"test_limit.py::test_fail[{i}]" for i in range(6)]
    if runner == "xdist" and not override:
        # Already-running tests can finish after xdist starts shutting down.
        calls = [e.nodeid for e in result.events]
        assert result.status in (1, 2), result.output
        assert 2 <= len(calls) == len(set(calls))
        assert set(calls) <= set(nodes)
        return
    result.check(1, nodes if override else nodes[:2])
    if runner in BURST:
        assert ("falling back" in result.output) == (not override)
        assert ("burst: gw" in result.output) == override
        assert all(bool(e.worker) == override for e in result.events)


SELECTION = {
    "pytest.ini": """
        [pytest]
        testpaths = suite
        markers =
            chosen: selected by marker
        addopts = --strict-markers
    """,
    "test_decoy.py": """
        raise RuntimeError("ignored testpaths")
    """,
    "suite/conftest.py": """
        import pytest
        from probe import record

        @pytest.fixture
        def price(request):
            record(request, "setup")
            yield 7
            record(request, "teardown")
    """,
    "suite/test_cart.py": """
        import pytest
        from probe import record

        def pytest_generate_tests(metafunc):
            if "quantity" in metafunc.fixturenames:
                metafunc.parametrize("quantity", [1, 2], ids=["single", "pair"])

        @pytest.mark.chosen
        def test_checkout(request, price, quantity):
            record(request)
            assert price * quantity in (7, 14)
    """,
    "suite/test_stock.py": """
        from probe import record

        def test_stock(request, price):
            record(request)
            assert price == 7
    """,
}
SINGLE = "suite/test_cart.py::test_checkout[single]"
PAIR = "suite/test_cart.py::test_checkout[pair]"
STOCK = "suite/test_stock.py::test_stock"


@pytest.mark.parametrize("runner", [SERIAL, *BURST])
@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ((), [SINGLE, PAIR, STOCK]),
        (("suite/test_cart.py",), [SINGLE, PAIR]),
        ((PAIR,), [PAIR]),
        (("-k", "single or stock"), [SINGLE, STOCK]),
        (("-m", "chosen"), [SINGLE, PAIR]),
        (("-k", "absent"), []),
    ],
    ids=["config", "path", "node", "keyword", "mark", "empty"],
)
def test_selection_and_fixtures(tmp_path, runner, args, expected):
    result = run(tmp_path, runner, SELECTION, *args)
    result.check(0 if expected else 5, expected)
    assert {e.nodeid for e in result.events} == set(expected)
    for nodeid in expected:
        events = [e for e in result.events if e.nodeid == nodeid]
        assert [e.phase for e in events] == ["setup", "call", "teardown"]
        assert len({e.pid for e in events}) == 1


@pytest.mark.parametrize("runner", [SERIAL, *BURST])
def test_collect_only(tmp_path, runner):
    result = run(tmp_path, runner, SELECTION, "--collect-only", "-q")
    result.check(0, [])
    assert not result.events
    for nodeid in (SINGLE, PAIR, STOCK):
        assert result.output.splitlines().count(nodeid) == 1


@pytest.mark.parametrize("runner", [SERIAL, *BURST])
def test_cross_file_deselection(tmp_path, runner):
    files = {
        "conftest.py": """
            from pathlib import Path

            def pytest_collection_modifyitems(config, items):
                if any(item.name == "test_trigger" for item in items):
                    drop = [i for i in items if i.name == "test_target"]
                    if drop:
                        Path("saw-both").touch()
                        items[:] = [i for i in items if i not in drop]
                        config.hook.pytest_deselected(items=drop)
        """,
        "test_a.py": """
            from probe import record

            def test_target(request):
                record(request)
                assert False, "deselected by another file"
        """,
        "test_z.py": """
            from pathlib import Path
            from probe import record

            def test_trigger(request):
                record(request)
                assert Path("saw-both").exists()
        """,
    }
    result = run(tmp_path, runner, files)
    result.check(0, ["test_z.py::test_trigger"])
    assert result.events[0].worker is None
    assert "1 deselected" in result.output
    if runner in BURST:
        assert "pytest_collection_modifyitems" in result.output


@pytest.mark.parametrize("runner", [SERIAL, *BURST])
def test_collection_error(tmp_path, runner):
    files = {"test_bad.py": 'raise RuntimeError("cannot import suite")'}
    result = run(tmp_path, runner, files)
    result.check(2, [])
    assert "test_bad.py" in result.output
    assert "RuntimeError: cannot import suite" in result.output
