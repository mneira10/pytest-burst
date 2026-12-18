"""Placement oracles shared by installed Burst entry points and real xdist."""

import re
from collections import Counter
from importlib.metadata import version

import pytest

from .project import BURST, XDIST, run

MODES = ("loadfile", "loadscope", "loadgroup")


@pytest.mark.parametrize("mode", ["worksteal", *MODES])
def test_one_worker_preserves_interleaved_hook_order(tmp_path, mode):
    files = {
        "conftest.py": """
            def pytest_collection_modifyitems(items):
                items.sort(key=lambda item: item.name)
        """,
        "test_a.py": """
            import pytest
            from probe import record
            pytestmark = pytest.mark.xdist_group("a")
            def test_2(request): record(request, "visit")
            def test_4(request): record(request, "visit")
            def test_5(request): record(request, "visit")
        """,
        "test_b.py": """
            import pytest
            from probe import record
            pytestmark = pytest.mark.xdist_group("b")
            def test_1(request): record(request, "visit")
            def test_3(request): record(request, "visit")
        """,
    }
    serial = run(tmp_path / "serial", "serial", files)
    result = run(tmp_path / "burst", "plugin", files, "-n1", f"--dist={mode}")
    assert serial.status == result.status == 0, result.output
    assert {e.worker for e in result.events} == {"gw0"}
    assert [e.nodeid for e in result.events] == [e.nodeid for e in serial.events]


def owner(result, *nodeids):
    workers = {
        e.worker for e in result.events if e.nodeid in nodeids and e.phase == "call"
    }
    assert len(workers) == 1, result.events
    return workers.pop()


def check_fixture(result, nodeid, workers):
    observed = Counter(
        (e.worker, e.phase)
        for e in result.events
        if e.nodeid == nodeid and e.phase in ("open", "close")
    )
    assert observed == Counter((w, p) for w in workers for p in ("open", "close"))


@pytest.mark.parametrize("mode", MODES)
def test_placement_honors_controller_exclusions(tmp_path, mode):
    source = "from probe import record\ndef test_ok(request): record(request)"
    poison = 'raise AssertionError("ignored file was imported")'
    result = run(
        tmp_path,
        "native",
        {
            "test_a.py": source,
            "test_b.py": source,
            "test_ignore.py": poison,
            "test_other_skip.py": poison,
        },
        f"--dist={mode}",
        "--ignore=test_ignore.py",
        "--ignore-glob=*_skip.py",
    )
    result.check(0, ["test_a.py::test_ok", "test_b.py::test_ok"])
    result.check_workers()


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("mixed", [False, True])
def test_explicit_files_preserve_full_ordered_collection(tmp_path, mode, mixed):
    # A cached root report must still lead to both subdirectories, even
    # after pytest requested a fresh report for a file in the root.
    paths = [
        "test_first.py",
        "test_top.py",
        "pkg/test_z.py",
        "sub/test_b.py",
        "pkg/manual.py",
    ]
    expected = [f"{p}::test_ok" for p in paths]
    source = """
        from probe import record
        def test_ok(request): record(request)
    """
    files = {
        **dict.fromkeys(paths, source),
        "pkg/__init__.py": "",
        "pkg/test_sibling.py": "raise AssertionError('not selected')",
        "conftest.py": f"""
            def pytest_collection_modifyitems(items):
                assert [item.nodeid for item in items] == {expected!r}
                items.pop(1)
        """,
    }
    if mixed:
        # A leading node ID needs a report before the first bare file.
        # Later the same root report serves a node ID and a whole directory.
        paths = [expected[0], "test_top.py", expected[2], "sub", "pkg/manual.py"]
        files["pkg/test_z.py"] = """
            from probe import record
            def test_ok(request): record(request)
            def test_unselected(): assert False
        """
    result = run(tmp_path, "native", files, f"--dist={mode}", "--ignore=pkg", *paths)
    expected.pop(1)
    result.check(0, expected)
    result.check_workers()


@pytest.mark.parametrize("runner", [XDIST, *BURST])
@pytest.mark.parametrize("mode", ["loadfile", "loadscope"])
def test_files_classes_and_module_functions(tmp_path, runner, mode):
    source = """
        import pytest
        from probe import record

        pytestmark = pytest.mark.xdist_group("ignored")

        @pytest.fixture(scope="module", autouse=True)
        def module_resource(request):
            record(request, "open")
            yield
            record(request, "close")

        def test_a(request): record(request)
        def test_b(request): record(request)

        class TestOne:
            @pytest.fixture(scope="class", autouse=True)
            def resource(self, request):
                record(request, "open")
                yield
                record(request, "close")

            def test_a(self, request): record(request)
            def test_b(self, request): record(request)

        class TestTwo:
            def test_a(self, request): record(request)
            def test_b(self, request): record(request)
    """
    files = {"test_one.py": source}
    if mode == "loadfile":
        files["test_two.py"] = source
    result = run(tmp_path, runner, files, f"--dist={mode}", "--strict-markers")
    expected = []
    for name in files:
        workers = set()
        for scope in ("", "::TestOne", "::TestTwo"):
            pair = [f"{name}{scope}::test_{suffix}" for suffix in ("a", "b")]
            expected.extend(pair)
            worker = owner(result, *pair)
            workers.add(worker)
            if scope == "::TestOne":
                check_fixture(result, name + scope, [worker])
        assert len(workers) == (1 if mode == "loadfile" else 2)
        # Consecutive units in the same module keep its fixture alive.
        check_fixture(result, name, workers)
    result.check(0, expected)
    result.check_workers()


@pytest.mark.parametrize("runner", [XDIST, *BURST])
def test_overlapping_fixture_groups_across_files(tmp_path, runner):
    if runner == "xdist" and tuple(map(int, version("pytest-xdist").split(".")[:2])) < (
        3,
        9,
    ):
        pytest.skip("use the xdist control with combined marks and unmodified node IDs")
    files = {
        "conftest.py": """
            import pytest
            from probe import record

            def backend(name):
                return pytest.param(name, marks=pytest.mark.xdist_group(name=name))

            @pytest.fixture(scope="session", params=[backend("a"), backend("b")])
            def store(request):
                record(request, "open")
                yield request.param
                record(request, "close")
        """,
        "test_a.py": """
            import pytest
            from probe import record
            pytestmark = pytest.mark.xdist_group("shared")

            @pytest.mark.xdist_group("shared")
            def test_write(request, store):
                record(request)

            @pytest.mark.xdist_group("b")
            @pytest.mark.xdist_group(name="shared")
            def test_other(request):
                record(request)
        """,
        "test_b.py": """
            import pytest
            from probe import record

            @pytest.mark.xdist_group(name="shared")
            class TestRead:
                def test_read(self, request, store):
                    record(request)

            @pytest.mark.xdist_group("a_shared")
            def test_combined(request):
                record(request)
        """,
    }
    result = run(tmp_path, runner, files, "--dist=loadgroup", "--strict-markers")
    groups = [
        [
            f"test_a.py::test_write[{param}]",
            f"test_b.py::TestRead::test_read[{param}]",
            other,
        ]
        for param, other in (
            ("a", "test_b.py::test_combined"),
            ("b", "test_a.py::test_other"),
        )
    ]
    result.check(0, groups[0] + groups[1])
    result.check_workers()
    # Sharing just one component doesn't merge two different combined keys.
    assert {owner(result, *group) for group in groups} == {"gw0", "gw1"}
    check_fixture(result, "", ["gw0", "gw1"])


@pytest.mark.parametrize("runner", BURST)
def test_final_selection_and_dynamic_groups(tmp_path, runner):
    files = {
        "conftest.py": """
            import pytest

            def pytest_collection_modifyitems(items):
                for item in items:
                    if item.name == "test_dynamic":
                        item.add_marker(pytest.mark.xdist_group(name="default"))
        """,
        "test_groups.py": """
            import pytest
            from probe import record

            @pytest.mark.xdist_group
            def test_default(request): record(request)
            def test_dynamic(request): record(request)

            def pytest_generate_tests(metafunc):
                if "value" in metafunc.fixturenames:
                    mark = pytest.mark.xdist_group("other")
                    metafunc.parametrize("value", [
                        pytest.param(i, marks=mark, id=f"v::{i}@example") for i in range(2)
                    ])

            def test_generated(request, value): record(request)
            def test_excluded(): assert False
        """,
    }
    result = run(tmp_path, runner, files, "--dist=loadgroup", "-k", "not excluded")
    default = ["test_groups.py::test_default", "test_groups.py::test_dynamic"]
    generated = [f"test_groups.py::test_generated[v::{i}@example]" for i in range(2)]
    result.check(0, default + generated)
    result.check_workers()
    assert owner(result, *default) != owner(result, *generated)


def test_uneven_files_reserve_the_actual_next_item_for_teardown(tmp_path):
    files = {
        "conftest.py": """
            import pytest
            from probe import record

            @pytest.fixture(scope="session", autouse=True)
            def observe(request):
                class Observer:
                    def pytest_runtest_teardown(self, nextitem):
                        record(request, "next=" + (nextitem.nodeid if nextitem else "end"))

                request.config.pluginmanager.register(Observer())
        """,
    }
    groups = []
    for size in (5, 3, 2):
        name = f"test_{size}.py"
        files[name] = f"""
            import pytest
            from probe import record

            @pytest.mark.parametrize("i", range({size}))
            def test_case(request, i): record(request)
        """
        groups.append([f"{name}::test_case[{i}]" for i in range(size)])

    result = run(tmp_path, "native", files, "--dist=loadfile", trace=True)
    large, medium, small = groups
    result.check(0, large + medium + small)
    result.check_workers()
    for calls in (large, medium + small):
        worker = owner(result, *calls)
        events = [e for e in result.events if e.worker == worker]
        assert [e.nodeid for e in events if e.phase == "call"] == calls
        assert [e.phase for e in events if e.phase.startswith("next=")] == [
            f"next={node}" for node in calls[1:] + ["end"]
        ]
    for group in groups:
        worker = owner(result, *group)
        trace = rf"burst: {worker} took task \d+: {re.escape(group[0])}"
        assert re.search(trace, result.output)


@pytest.mark.parametrize("mode", MODES)
def test_only_whole_unstarted_units_can_be_stolen(tmp_path, mode):
    # Block the first worker inside a unit until its peer finishes every
    # unit except the running one and its reserved fixture lookahead.
    source = """
        from pathlib import Path
        import pytest
        from probe import record, wait_for

        pytestmark = pytest.mark.xdist_group(Path(__file__).stem)

        def test_start(request):
            record(request)
            try:
                Path("busy").mkdir()
            except FileExistsError:
                return
            wait_for(lambda: len(list(Path("busy").iterdir())) == 6, "no steal")

        def test_end(request):
            record(request)
            Path("busy", Path(__file__).stem).touch()
    """
    files = {f"test_unit_{i}.py": source for i in range(8)}
    result = run(tmp_path, "native", files, f"--dist={mode}", trace=True)
    pairs = {name: [f"{name}::test_start", f"{name}::test_end"] for name in files}
    result.check(0, [node for pair in pairs.values() for node in pair])
    result.check_workers()
    owners = {name: owner(result, *pair) for name, pair in pairs.items()}
    assert sorted(Counter(owners.values()).values()) == [2, 6]
    steals = re.findall(
        r"burst: (gw\d+) stole task \d+ from (gw\d+): (test_unit_\d+\.py)::test_start",
        result.output,
    )
    assert steals, result.output
    for thief, donor, name in steals:
        assert thief != donor
        assert owners[name] == thief


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("args", [("-n0",), ("-x",), ("--collect-only",)])
def test_serial_safeguards(tmp_path, mode, args):
    files = {
        "test_serial.py": """
            import pytest
            from probe import record

            @pytest.mark.xdist_group("group")
            def test_once(request, worker_id):
                assert worker_id == "master"
                record(request)
        """
    }
    result = run(tmp_path, "plugin", files, f"--dist={mode}", "--strict-markers", *args)
    result.check(0, [] if "--collect-only" in args else ["test_serial.py::test_once"])
    assert ("falling back" in result.output) == ("-n0" not in args)


@pytest.mark.parametrize("vary", ["key", "nodeid"])
def test_manifest_disagreement_prevents_any_execution(tmp_path, vary):
    files = {
        "test_disagree.py": f"""
            import os
            import pytest
            from probe import record
            worker = os.environ["PYTEST_XDIST_WORKER"]

            @pytest.mark.xdist_group(worker if "{vary}" == "key" else "same")
            @pytest.mark.parametrize("x", [worker if "{vary}" == "nodeid" else 1])
            def test_never(request, x): record(request)
        """
    }
    result = run(tmp_path, "native", files, "--dist=loadgroup")
    result.check(3, [])
    assert "different tests or placement keys" in result.output


def test_worker_crash_never_replays_or_splits_a_group(tmp_path):
    files = {
        "test_crash.py": """
            import os
            import pytest
            from probe import record
            pytestmark = pytest.mark.xdist_group("together")

            def test_once(request):
                record(request)
                os._exit(17)

            def test_never(request): record(request)
        """
    }
    result = run(tmp_path, "native", files, "--dist=loadgroup")
    result.check(3, ["test_crash.py::test_once"])
    assert "falling back" not in result.output


@pytest.mark.parametrize("runner", [XDIST, *BURST])
def test_ungrouped_parameters_are_independent(tmp_path, runner):
    files = {
        "test_free.py": """
            import pytest
            from probe import record

            @pytest.mark.parametrize("value", [0, 1, 2], ids=["a@example", "b@example", "drop"])
            def test_free(request, value):
                record(request)
        """
    }
    result = run(tmp_path, runner, files, "--dist=loadgroup", "-k", "not drop")
    result.check(0, [f"test_free.py::test_free[{c}@example]" for c in "ab"])
    result.check_workers()


def test_loadscope_uses_collector_for_parameter_ids_with_separators(tmp_path):
    files = {
        "test_params.py": """
            import pytest
            from probe import record

            @pytest.mark.parametrize("n", [1, 2], ids=["a::1", "b::2"])
            def test_free(request, n): record(request)

            class TestCase:
                @pytest.mark.parametrize("n", [1, 2], ids=["a::1", "b::2"])
                def test_method(self, request, n): record(request)
        """
    }
    result = run(tmp_path, "plugin", files, "--dist=loadscope")
    free, methods = [
        [f"test_params.py::{test}[{param}]" for param in ("a::1", "b::2")]
        for test in ("test_free", "TestCase::test_method")
    ]
    result.check(0, free + methods)
    result.check_workers()
    assert owner(result, *free) != owner(result, *methods)


def test_collection_error_before_dispatch_is_reported_once(tmp_path):
    files = {
        "test_early.py": "from probe import record\ndef test_never(request): record(request)",
        "test_late.py": "raise ValueError('collection failed')",
    }
    result = run(tmp_path, "native", files, "--dist=loadfile")
    result.check(2, [])
    assert "ValueError: collection failed" in result.output
    assert "1 error" in result.output


@pytest.mark.parametrize(("keyword", "status"), [("selected", 1), ("absent", 5)])
def test_selection_and_teardown_outcomes(tmp_path, keyword, status):
    files = {
        "test_status.py": """
            import pytest
            from probe import record

            @pytest.fixture(scope="session")
            def store():
                yield
                raise RuntimeError("cannot close store")

            def test_selected(request, store): record(request)
            def test_other(): assert False
        """
    }
    result = run(tmp_path, "native", files, "--dist=loadgroup", "-k", keyword)
    result.check(status, ["test_status.py::test_selected"] if status == 1 else [])
    assert "falling back" not in result.output
    if status == 1:
        assert "cannot close store" in result.output
        assert "1 passed, 1 error" in result.output
