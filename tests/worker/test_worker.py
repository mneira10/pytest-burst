"""Drive the real worker over pipes, without requiring the Rust controller."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from textwrap import dedent
from threading import Timer
from types import SimpleNamespace

import pytest

WORKER = [sys.executable, "-m", "pytest_burst.worker"]
SOURCE = Path(__file__).resolve().parents[2] / "python"
INIT = {"type": "init", "args": []}
SHUTDOWN = {"type": "shutdown"}


def environment():
    env = {
        key: value for key, value in os.environ.items() if not key.startswith("PYTEST_")
    }
    env.update(
        PYTHONPATH=str(SOURCE),
        PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
        PYTEST_XDIST_WORKER="gw3",
        PYTEST_XDIST_WORKER_COUNT="4",
        PYTEST_XDIST_TESTRUNUID="some-run-id",
        PYTEST_ADDOPTS="-n auto --dist=worksteal",
    )
    return env


def write(path, source):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(dedent(source), encoding="utf-8")


def run_worker(directory, commands, *, fatal=False, cancelled_at=None):
    result = subprocess.run(
        WORKER,
        cwd=directory,
        env=environment(),
        input="".join(json.dumps(command) + "\n" for command in commands),
        check=False,
        capture_output=True,
        encoding="utf-8",
        timeout=30,
    )
    events = [json.loads(line) for line in result.stdout.splitlines()]
    if fatal:
        assert result.returncode != 0
        assert events[-1]["type"] == "error", result.stderr
        assert events[-1]["message"]
    else:
        assert result.returncode == 0, result.stderr
        assert events[0] == {"type": "ready"}
        if cancelled_at is not None:
            task_id, completed = cancelled_at
            assert commands[-1] == SHUTDOWN
            assert events[-1] == {
                "type": "checkpoint",
                "task_id": task_id,
                "completed": completed,
            }
            assert not any(
                e["type"] == "done" and e["task_id"] == task_id for e in events
            )
        elif len(commands) > 2:
            assert events[-1]["type"] == "done"
    return events, result.stderr


def task(task_id, path):
    return {"type": "run", "task_id": task_id, "path": path}


def placement_task(paths):
    return {
        "type": "collect_placement",
        "task_id": 1,
        "dist": "loadscope",
        "paths": paths,
    }


def test_idle_shutdown_never_collects(tmp_path):
    write(tmp_path / "test_never.py", 'from pathlib import Path\nPath("seen").touch()')
    events, _ = run_worker(tmp_path, [INIT, SHUTDOWN])
    assert events == [{"type": "ready"}]
    assert not (tmp_path / "seen").exists()


def test_worker_imports_through_unconfigure(tmp_path):
    write(tmp_path / "pytest.ini", "[pytest]\ntestpaths = tests\n")
    for name in ("hashlib", "base64"):
        write(tmp_path / f"tests/{name}.py", 'raise AssertionError("shadow imported")')
    write(
        tmp_path / "tests/conftest.py",
        """
        import base64  # noqa: F401
        import hashlib  # noqa: F401
        import sys
        from pathlib import Path


        def check(phase):
            assert "pytest_burst.plugin" in sys.modules
            for name in ("preflight", "_controller", "_plugins", "_hypothesis", "_async"):
                assert "pytest_burst." + name not in sys.modules
            Path(phase).touch()

        check("initial")

        def pytest_unconfigure():
            check("finished")
        """,
    )
    write(
        tmp_path / "tests/test_one.py",
        """
        def test_one(worker_id, testrun_uid):
            assert (worker_id, testrun_uid) == ("gw3", "some-run-id")
        """,
    )
    events, _ = run_worker(tmp_path, [INIT, task(0, "tests/test_one.py"), SHUTDOWN])
    assert events[-1]["exitstatus"] == 0, events
    assert (tmp_path / "initial").exists()
    assert (tmp_path / "finished").exists()


def test_missing_required_worker_plugin_fails_before_ready(tmp_path, monkeypatch):
    monkeypatch.setenv("_PYTEST_BURST_HYPOTHESIS", "1")
    events, stderr = run_worker(tmp_path, [INIT, SHUTDOWN], fatal=True)
    assert [event["type"] for event in events] == ["error"]
    assert "missing Hypothesis entry point on worker" in stderr


@pytest.mark.skipif(os.name != "posix", reason="POSIX initial conftest search")
def test_initial_conftest_search_does_not_stat_every_test_file(tmp_path):
    write(tmp_path / "pytest.ini", "[pytest]\n")
    write(
        tmp_path / "observe.py",
        """
        from pathlib import Path

        original = Path.is_dir
        checked = []

        def is_dir(path):
            if path.name.startswith("test_") and path.suffix == ".py":
                checked.append(path.name)
            return original(path)

        Path.is_dir = is_dir

        def pytest_configure(config):
            Path.is_dir = original
            assert not checked
            assert config.getini("testpaths") == []
            assert config.args == [str(Path.cwd())]
        """,
    )
    for i in range(20):
        write(tmp_path / f"test_{i}.py", "def test_ok(): pass")
    init = {"type": "init", "args": ["-p", "observe", "--ignore=test_1.py"]}
    events, _ = run_worker(tmp_path, [init, task(0, "test_0.py"), SHUTDOWN])
    assert events[1]["nodeids"] == ["test_0.py::test_ok"]


@pytest.mark.parametrize(
    ("directory", "testpaths"),
    [(".", ""), ("test_plugins", ""), ("suite", "suite")],
)
def test_initial_conftests_load_before_ignores(tmp_path, directory, testpaths):
    write(tmp_path / "pytest.ini", f"[pytest]\ntestpaths = {testpaths}\n")
    write(
        tmp_path / directory / "conftest.py",
        """
        from pathlib import Path

        def pytest_configure(config):
            Path("configured").write_text(",".join(config.getini("testpaths")))
        """,
    )
    init = {"type": "init", "args": [f"--ignore={directory}"]}
    run_worker(tmp_path, [init, SHUTDOWN])
    assert (tmp_path / "configured").read_text() == testpaths


def test_initial_hook_can_supply_testpaths(tmp_path):
    write(tmp_path / "pytest.ini", "[pytest]\n")
    write(
        tmp_path / "configure.py",
        """
        def pytest_load_initial_conftests(early_config):
            assert early_config.getini("testpaths") == []
            early_config.addinivalue_line("testpaths", "specs")
        """,
    )
    write(
        tmp_path / "specs/conftest.py",
        """
        from pathlib import Path

        def pytest_configure(config):
            assert config.getini("testpaths") == ["specs"]
            Path("configured").touch()
        """,
    )
    init = {"type": "init", "args": ["-p", "configure"]}
    run_worker(tmp_path, [init, SHUTDOWN])
    assert (tmp_path / "configured").exists()


@pytest.mark.parametrize("mode", ["worksteal", "placement", "mixed"])
def test_directory_work_scales_with_assignments(tmp_path, mode):
    # Observe pytest's actual directory reports without registering a custom
    # collection hook (which must retain normal sibling enumeration).
    for size in (100, 1000):
        root = tmp_path / str(size)
        write(root / "pytest.ini", "[pytest]\n")
        write(
            root / "conftest.py",
            """
            import atexit
            import json
            import sys
            from collections import Counter
            from pathlib import Path
            import pytest
            from _pytest import main

            counts = Counter()
            scanning = None
            original = main.collect_one_node

            def count(collector):
                global scanning
                if not isinstance(collector, pytest.Directory):
                    return original(collector)
                scanning = str(collector.path)
                report = original(collector)
                scanning = None
                counts[type(collector).__name__] += len(report.result)
                return report

            def audit(event, args):
                if scanning and event in ("os.scandir", "os.listdir") and args[0] == scanning:
                    counts["scans"] += 1

            main.collect_one_node = count
            sys.addaudithook(audit)
            atexit.register(lambda: Path("counts").write_text(json.dumps(counts)))
            """,
        )
        write(root / "test_sibling.py", "raise AssertionError('unassigned')")
        write(root / "pkg/__init__.py", "")
        paths = [f"pkg/test_{i}.py" for i in reversed(range(size))]
        if mode == "mixed":
            paths[::2] = [f"test_top_{i}.py" for i in range(size // 2)]
        for path in paths:
            write(root / path, "def test_item(): pass")
        if mode != "worksteal":
            # The manifest must follow argument order, even when it differs
            # from the filesystem order. No execution has been authorized.
            args = paths.copy()
            if mode == "mixed":
                # Repeat: root file, package file, root node, package node.
                args = [
                    path if i % 4 < 2 else f"{path}::test_item"
                    for i, path in enumerate(paths)
                ]
            events, _ = run_worker(root, [INIT, placement_task(args), SHUTDOWN])
            assert events[1]["items"] == [[f"{p}::test_item", p] for p in paths]
            assert events[2] == {"type": "done", "task_id": 1, "exitstatus": 0}
        else:
            commands = [task(i, path) for i, path in enumerate(paths)]
            events, _ = run_worker(root, [INIT, *commands, SHUTDOWN])
            assert [e["nodeids"] for e in events if e["type"] == "collected"] == [
                [f"{path}::test_item"] for path in paths
            ]
            statuses = [e["exitstatus"] for e in events if e["type"] == "done"]
            assert statuses == [0] * size
        counts = json.loads((root / "counts").read_text())
        if mode == "mixed":
            # Each root report needs two files and one shared package.
            assert counts["Dir"] == 3 * (size // 4)
            assert counts["Package"] == size // 2
        else:
            assert counts["Package"] == size
            # Placement shares the root directory report across all arguments.
            assert counts["Dir"] == (2 if mode == "placement" else size)
        assert counts.get("scans", 0) <= 2  # At most once per directory.


def test_placement_mixed_selectors_keep_cached_siblings(tmp_path):
    for name in ("a", "b", "c"):
        write(
            tmp_path / f"test_{name}.py", "def test_one(): pass\ndef test_two(): pass"
        )
    # Unlike a bare filename, a node ID can reuse the preceding directory
    # report. It must still contain the other files.
    paths = ["test_b.py", "test_a.py::test_two", "test_c.py::test_one"]
    events, _ = run_worker(tmp_path, [INIT, placement_task(paths), SHUTDOWN])
    assert [node for node, _ in events[1]["items"]] == [
        "test_b.py::test_one",
        "test_b.py::test_two",
        *paths[1:],
    ]


def test_placement_checks_each_selector_path_once_per_report(
    tmp_path, request, monkeypatch
):
    from pytest_burst.worker import _placement_reports

    checked = []

    class Target(type(tmp_path)):
        def is_file(self):
            checked.append(self.name)
            return super().is_file()

    a, b, c = [Target(tmp_path / f"{name}.py") for name in "abc"]
    for path in (a, b, c):
        path.touch()
    args = [
        SimpleNamespace(path=path, parts=[] if path == c else [f"test_{i}"])
        for i, path in enumerate([a, b, a, b, c, a, a])
    ]
    monkeypatch.setattr(request.session, "_initial_parts", args)
    reports = _placement_reports(request.session)
    assert checked == ["a.py", "b.py", "c.py", "a.py"]
    assert [list(children) for children in reports[tmp_path]] == [[a, b], [c, a]]


def test_placement_selectors_across_bare_file_and_directory(tmp_path):
    write(
        tmp_path / "test_a.py",
        "def test_one(): pass\ndef test_two(): pass\ndef test_three(): pass",
    )
    for name in ("test_b.py", "test_c.py", "tree/sub/test_d.py"):
        write(tmp_path / name, "def test_it(): pass")
    # Repeated selectors share the initial report. The bare file refreshes
    # it, so the last selector must add test_a.py back to the new report.
    paths = [
        "test_a.py::test_three",
        "test_b.py::test_it",
        "./test_a.py::test_one",
        "test_c.py",
        "test_a.py::test_two",
        "tree",
    ]
    events, _ = run_worker(tmp_path, [INIT, placement_task(paths), SHUTDOWN])
    assert [node for node, _ in events[1]["items"]] == [
        paths[0],
        paths[1],
        "test_a.py::test_one",
        "test_c.py::test_it",
        paths[4],
        "tree/sub/test_d.py::test_it",
    ]
    assert events[2]["exitstatus"] == 0


@pytest.mark.parametrize("placement", [False, True])
def test_late_conftest_hooks_still_see_siblings(tmp_path, placement):
    # This conftest loads inside pytest_make_collect_report, after the worker
    # has already collected the parent directory.
    write(
        tmp_path / "suite/conftest.py",
        """
        def pytest_ignore_collect(collection_path):
            return collection_path.name == "test_ignored.py"

        def pytest_collect_file(file_path):
            if file_path.suffix == ".py":
                with open("seen", "a") as log:
                    print(file_path.name, file=log)
        """,
    )
    for name in ("a", "b", "ignored"):
        write(tmp_path / f"suite/test_{name}.py", "def test_ok(): pass")
    paths = ["suite/test_a.py", "suite/test_b.py"]
    if placement:
        commands = [placement_task(paths)]
    else:
        commands = [task(i, path) for i, path in enumerate(paths)]
    events, _ = run_worker(tmp_path, [INIT, *commands, SHUTDOWN])
    statuses = [e["exitstatus"] for e in events if e["type"] == "done"]
    assert statuses == [0] * len(commands)
    assert (tmp_path / "seen").read_text().splitlines() == [
        "conftest.py",
        "test_a.py",
        "test_b.py",
    ] * 2


def test_directory_listing_cannot_supply_stale_collectors(tmp_path):
    write(
        tmp_path / "test_first.py",
        """
        from pathlib import Path

        def test_rename():
            Path("test_old.py").rename("test_new.py")
        """,
    )
    write(tmp_path / "test_old.py", "def test_moved(): pass")
    events, stderr = run_worker(
        tmp_path,
        [
            INIT,
            task(0, "test_first.py"),
            task(1, "test_old.py"),
            task(2, "test_new.py"),
            SHUTDOWN,
        ],
    )
    assert [e["exitstatus"] for e in events if e["type"] == "done"] == [0, 4, 0]
    assert "test_old.py" in stderr
    assert [e["nodeids"] for e in events if e["type"] == "collected"] == [
        ["test_first.py::test_rename"],
        [],
        ["test_new.py::test_moved"],
    ]


def test_ignored_sibling_link_does_not_force_rescans(tmp_path):
    try:
        (tmp_path / "loop").symlink_to("loop")
    except OSError as error:
        pytest.skip(f"cannot create a self-referencing symlink: {error}")
    write(
        tmp_path / "conftest.py",
        """
        import os
        from pathlib import Path

        def pytest_sessionstart(session):
            original = os.scandir

            def scan(path):
                if path == session.config.rootpath:
                    with Path("scans").open("a") as stream:
                        stream.write("x")
                return original(path)

            os.scandir = scan
        """,
    )
    paths = ["test_a.py", "test_b.py", "test_c.py"]
    for path in paths:
        write(tmp_path / path, "def test_ok(): pass")
    commands = [task(i, path) for i, path in enumerate(paths)]
    events, _ = run_worker(tmp_path, [INIT, *commands, SHUTDOWN])
    assert [e["exitstatus"] for e in events if e["type"] == "done"] == [0, 0, 0]
    assert (tmp_path / "scans").read_text() == "x"


def test_directory_entry_errors_still_reach_pytest(tmp_path):
    write(
        tmp_path / "conftest.py",
        """
        import os
        from contextlib import nullcontext

        class BrokenEntry:
            name = "other"

            def is_file(self):
                raise PermissionError("unreadable sibling")

        def pytest_sessionstart(session):
            original = os.scandir

            def scan(path):
                if path == session.config.rootpath:
                    with original(path) as entries:
                        return nullcontext([*entries, BrokenEntry()])
                return original(path)

            os.scandir = scan
        """,
    )
    write(tmp_path / "test_ok.py", "def test_ok(): pass")
    events, _ = run_worker(tmp_path, [INIT, task(0, "test_ok.py"), SHUTDOWN])
    assert events[1]["nodeids"] == []
    reports = [e["data"] for e in events if e["type"] == "collect_report"]
    assert len(reports) == 1
    assert "unreadable sibling" in str(reports[0]["longrepr"])


def test_live_assignments_share_session_until_shutdown(tmp_path):
    write(
        tmp_path / "conftest.py",
        """
        from pathlib import Path

        def pytest_sessionstart(session):
            Path("trace").write_text("start\\n")

        def pytest_sessionfinish(session, exitstatus):
            with open("trace", "a") as f:
                print("finish", exitstatus, session.testscollected, file=f)
    """,
    )
    write(
        tmp_path / "tests/conftest.py",
        """
        import pytest

        def record(text):
            with open("trace", "a") as f:
                print(text, file=f)

        @pytest.fixture(scope="session")
        def shared():
            record("open")
            yield []
            record("close")

        @pytest.fixture(scope="module", autouse=True)
        def module_cleanup(request):
            yield
            record("end " + request.node.name)
    """,
    )
    write(
        tmp_path / "tests/test_a.py",
        """
        def test_a(shared):
            assert not shared
            shared.append(42)
    """,
    )
    write(
        tmp_path / "tests/test_b.py",
        """
        from pathlib import Path
        Path("imported_b").touch()
        def test_b(shared):
            assert shared == [42]
    """,
    )
    write(
        tmp_path / "test_other/conftest.py",
        """
        import pytest
        @pytest.fixture
        def other():
            return 123
    """,
    )
    write(tmp_path / "test_other/test_c.py", "def test_c(other): assert other == 123")
    trace = tmp_path / "trace"
    with (
        (tmp_path / "diagnostics").open("w") as diagnostics,
        subprocess.Popen(
            WORKER,
            cwd=tmp_path,
            env=environment(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=diagnostics,
            encoding="utf-8",
        ) as process,
    ):
        # A worker waiting for the next command before flushing ready/done
        # would deadlock a real controller.
        timeout = Timer(30, process.kill)
        timeout.start()
        try:

            def send(command):
                print(json.dumps(command), file=process.stdin, flush=True)

            def receive():
                line = process.stdout.readline()
                assert line, (tmp_path / "diagnostics").read_text()
                return json.loads(line)

            send(INIT)
            assert receive() == {"type": "ready"}
            assert trace.read_text() == "start\n"
            for index, path in enumerate(
                ["tests/test_a.py", "tests/test_b.py", "test_other/test_c.py"]
            ):
                send(task(index, path))
                assert receive() == {
                    "type": "collected",
                    "task_id": index,
                    "nodeids": [f"{path}::{Path(path).stem}"],
                }
                for phase in ("setup", "call", "teardown"):
                    event = receive()
                    assert event["task_id"] == index
                    assert event["type"] == "report"
                    assert event["item_index"] == 0
                    assert event["data"]["when"] == phase
                    assert event["data"]["outcome"] == "passed", event
                assert receive() == {"type": "done", "task_id": index, "exitstatus": 0}
                assert "close" not in trace.read_text()
                if index == 0:
                    assert not (tmp_path / "imported_b").exists()
                    assert trace.read_text().endswith("end test_a.py\n")
            send(SHUTDOWN)
            assert process.stdout.read() == ""
            assert process.wait(timeout=10) == 0
        finally:
            timeout.cancel()
            if process.poll() is None:
                process.kill()
    lines = trace.read_text().splitlines()
    assert lines[:4] == ["start", "open", "end test_a.py", "end test_b.py"]
    assert sorted(lines[4:]) == ["close", "finish 0 3"]


def test_hooks_generation_filters_and_node_selector(tmp_path):
    write(
        tmp_path / "pytest.ini",
        """
        [pytest]
        markers = chosen
    """,
    )
    write(
        tmp_path / "conftest.py",
        """
        def pytest_generate_tests(metafunc):
            if "number" in metafunc.fixturenames:
                metafunc.parametrize("number", [1, 2, 3], ids=["one", "two", "three"])

        def pytest_collection_modifyitems(items):
            items.reverse()

        def pytest_runtest_setup(item):
            item.user_properties.append(("seen", item.name))
    """,
    )
    write(
        tmp_path / "test_generated.py",
        """
        import pytest
        @pytest.mark.chosen
        def test_generated(number):
            assert number in (1, 3)
        def test_wrong_mark():
            assert False
    """,
    )
    write(
        tmp_path / "test_direct.py",
        """
        import pytest
        @pytest.mark.chosen
        class TestDirect:
            def test_exact(self, number):
                assert number == 3
    """,
    )
    direct = "test_direct.py::TestDirect::test_exact[three]"
    events, _ = run_worker(
        tmp_path,
        [
            {
                "type": "init",
                "args": ["--strict-markers", "-m", "chosen", "-k", "not two"],
            },
            task(5, "test_generated.py"),
            task(8, direct),
            SHUTDOWN,
        ],
    )
    assert [e["nodeids"] for e in events if e["type"] == "collected"] == [
        [
            "test_generated.py::test_generated[three]",
            "test_generated.py::test_generated[one]",
        ],
        [direct],
    ]
    calls = [e for e in events if e.get("data", {}).get("when") == "call"]
    assert [(e["task_id"], e["item_index"]) for e in calls] == [(5, 0), (5, 1), (8, 0)]
    assert all(e["data"]["outcome"] == "passed" for e in calls)
    assert calls[-1]["data"]["user_properties"] == [["seen", "test_exact[three]"]]


def test_repeated_node_ids_have_distinct_report_indexes(tmp_path):
    write(
        tmp_path / "conftest.py",
        "def pytest_collection_modifyitems(items): items.append(items[0])",
    )
    write(tmp_path / "test_twice.py", "def test_twice(): pass")
    events, _ = run_worker(tmp_path, [INIT, task(1, "test_twice.py"), SHUTDOWN])
    assert events[1]["nodeids"] == ["test_twice.py::test_twice"] * 2
    assert [e["item_index"] for e in events[2:-1]] == [0, 0, 0, 1, 1, 1]
    assert events[-1]["exitstatus"] == 0


def test_collect_only_does_not_execute(tmp_path):
    write(tmp_path / "test_selected.py", "def test_selected(): assert False")
    events, _ = run_worker(
        tmp_path,
        [
            {"type": "init", "args": ["--collect-only"]},
            task(1, "test_selected.py"),
            SHUTDOWN,
        ],
    )
    assert events[1:] == [
        {
            "type": "collected",
            "task_id": 1,
            "nodeids": ["test_selected.py::test_selected"],
        },
        {"type": "done", "task_id": 1, "exitstatus": 0},
    ]


def test_pytest_report_round_trip_and_task_local_status(tmp_path, pytestconfig):
    write(
        tmp_path / "test_outcomes.py",
        """
        import os
        import pytest

        @pytest.fixture
        def broken():
            raise ValueError("bad setup")

        @pytest.fixture
        def cleanup():
            yield
            pytest.fail("bad teardown")

        def test_failure():
            print("captured text")
            os.write(2, b"stderr text")
            value = 23
            assert value == 7

        @pytest.mark.skip(reason="unavailable")
        def test_skip():
            assert False

        @pytest.mark.xfail(reason="known")
        def test_expected():
            assert False

        def test_setup(broken):
            assert False

        def test_teardown(cleanup):
            pass
    """,
    )
    write(tmp_path / "test_good.py", "def test_good(): pass")
    events, stderr = run_worker(
        tmp_path,
        [
            INIT,
            task(0, "test_outcomes.py"),
            task(1, "test_good.py"),
            SHUTDOWN,
        ],
    )
    assert [e["exitstatus"] for e in events if e["type"] == "done"] == [1, 0]
    assert stderr == ""
    reports = [
        pytestconfig.hook.pytest_report_from_serializable(
            config=pytestconfig, data=e["data"]
        )
        for e in events
        if e["type"] == "report" and e["task_id"] == 0
    ]
    assert all(isinstance(r, pytest.TestReport) for r in reports)
    assert [(r.when, r.outcome) for r in reports] == [
        ("setup", "passed"),
        ("call", "failed"),
        ("teardown", "passed"),
        ("setup", "skipped"),
        ("teardown", "passed"),
        ("setup", "passed"),
        ("call", "skipped"),
        ("teardown", "passed"),
        ("setup", "failed"),
        ("teardown", "passed"),
        ("setup", "passed"),
        ("call", "passed"),
        ("teardown", "failed"),
    ]
    assert reports[1].capstdout == "captured text\n"
    assert reports[1].capstderr == "stderr text"
    assert "assert 23 == 7" in reports[1].longreprtext
    assert "unavailable" in reports[3].longreprtext
    assert reports[6].wasxfail == "known"
    assert "bad setup" in reports[8].longreprtext
    assert "bad teardown" in reports[-1].longreprtext


def test_collection_errors_skips_and_empty_tasks(tmp_path, pytestconfig):
    write(tmp_path / "test_error.py", 'raise ValueError("during import")')
    write(
        tmp_path / "test_skip.py",
        'import pytest; pytest.skip("skip file", allow_module_level=True)',
    )
    write(tmp_path / "test_empty.py", "def helper(): pass")
    write(tmp_path / "test_good.py", "def test_good(): pass")
    events, stderr = run_worker(
        tmp_path,
        [
            INIT,
            task(1, "test_error.py"),
            task(2, "test_skip.py"),
            task(3, "test_empty.py"),
            task(4, "test_good.py::test_missing"),
            task(5, "test_good.py"),
            SHUTDOWN,
        ],
    )
    assert [e["exitstatus"] for e in events if e["type"] == "done"] == [2, 5, 5, 4, 0]
    assert "test_missing" in stderr
    assert [e["nodeids"] for e in events if e["type"] == "collected"] == [
        [],
        [],
        [],
        [],
        ["test_good.py::test_good"],
    ]
    error, skipped = [
        pytestconfig.hook.pytest_report_from_serializable(
            config=pytestconfig, data=e["data"]
        )
        for e in events
        if e["type"] == "collect_report"
    ]
    assert isinstance(error, pytest.CollectReport)
    assert error.failed and "during import" in error.longreprtext
    assert skipped.skipped and "skip file" in skipped.longreprtext


def test_uncaptured_output_and_stdin_are_isolated(tmp_path):
    write(
        tmp_path / "test_é.py",
        """
        import os
        import subprocess
        import sys
        print("import noise")

        def test_io(pytestconfig):
            assert os.environ["PYTEST_BURST_WORKER"] == "1"
            assert pytestconfig.workerinput["workerid"] == "gw3"
            assert pytestconfig.workerinput["workercount"] == 4
            assert pytestconfig.workerinput["testrunuid"] == "some-run-id"
            assert os.read(0, 1) == b""
            print('{"type":"error","message":"user output"}')
            os.write(1, b"raw stdout")
            subprocess.run([sys.executable, "-c", "print('child output')"], check=True)
    """,
    )
    events, stderr = run_worker(
        tmp_path,
        [
            {"type": "init", "args": ["-s"]},
            task(1, "test_é.py"),
            SHUTDOWN,
        ],
    )
    assert [e["type"] for e in events] == [
        "ready",
        "collected",
        "report",
        "report",
        "report",
        "done",
    ]
    assert events[1]["nodeids"] == ["test_é.py::test_io"]
    assert events[-1]["exitstatus"] == 0
    for message in ["import noise", "user output", "raw stdout", "child output"]:
        assert message in stderr


def test_worker_identity_is_available_to_plugins(tmp_path):
    args = ["-p", "no:xdist", "-p", "no:xdist.looponfail"]
    if not (SOURCE / "pytest_burst/plugin.py").exists():
        # Stand in for the shared plugin in a worker-only source checkout.
        write(
            tmp_path / "fixture_provider.py",
            """
            import pytest
            @pytest.fixture
            def worker_id(pytestconfig):
                return pytestconfig.workerinput["workerid"]
            @pytest.fixture
            def testrun_uid(pytestconfig):
                return pytestconfig.workerinput["testrunuid"]
            """,
        )
        args.extend(["-p", "fixture_provider"])
    write(
        tmp_path / "test_identity.py",
        """
        import os

        def test_identity(worker_id, testrun_uid, pytestconfig):
            assert worker_id == os.environ["PYTEST_XDIST_WORKER"] == "gw3"
            assert testrun_uid == os.environ["PYTEST_XDIST_TESTRUNUID"] == "some-run-id"
            assert not pytestconfig.pluginmanager.hasplugin("dsession")
        """,
    )
    events, _ = run_worker(
        tmp_path,
        [{"type": "init", "args": args}, task(0, "test_identity.py"), SHUTDOWN],
    )
    assert events[-1]["exitstatus"] == 0, events


def test_failed_session_finalizer_is_fatal_after_done(tmp_path):
    write(
        tmp_path / "test_finalizer.py",
        """
        import pytest
        @pytest.fixture(scope="session")
        def resource():
            yield
            raise RuntimeError("late failure")
        def test_uses(resource): pass
    """,
    )
    events, _ = run_worker(
        tmp_path, [INIT, task(0, "test_finalizer.py"), SHUTDOWN], fatal=True
    )
    assert events[-2] == {"type": "done", "task_id": 0, "exitstatus": 0}
    assert "late failure" in events[-1]["message"]


def test_abort_never_reports_done_or_runs_next_assignment(tmp_path):
    write(
        tmp_path / "test_abort.py",
        'import pytest\ndef test_exit(): pytest.exit("stop", returncode=0)',
    )
    write(tmp_path / "test_later.py", 'from pathlib import Path\nPath("later").touch()')
    events, _ = run_worker(
        tmp_path,
        [
            INIT,
            task(0, "test_abort.py"),
            task(1, "test_later.py"),
            SHUTDOWN,
        ],
        fatal=True,
    )
    assert not (tmp_path / "later").exists()
    assert not any(e["type"] == "done" for e in events)
    assert "stop" in events[-1]["message"]


@pytest.mark.parametrize(
    "commands",
    [
        [SHUTDOWN],
        [["init"]],
        [{"type": "init", "args": [123]}],
        [{"type": "init", "args": ["--invalid-option"]}],
        [INIT],
        [INIT, task(True, "test_a.py")],
        [INIT, task(0, ".")],
        [INIT, task(0, "test_a.py"), task(0, "test_a.py"), SHUTDOWN],
    ],
)
def test_invalid_protocol_fails_closed(tmp_path, commands):
    write(
        tmp_path / "test_a.py",
        """
        def test_a():
            with open("runs", "a") as f:
                f.write("x")
    """,
    )
    run_worker(tmp_path, commands, fatal=True)
    runs = tmp_path / "runs"
    assert not runs.exists() or runs.read_text() == "x"


@pytest.mark.parametrize(
    "fault", ["shutdown", "disconnect", "stale", "used", "duplicate", "changed"]
)
def test_placement_checkpoint_requires_the_exact_reply_and_next_unit(tmp_path, fault):
    write(
        tmp_path / "test_items.py",
        """
        import pytest
        @pytest.fixture(scope="session", autouse=True)
        def resource():
            yield
            with open("runs", "a") as f:
                f.write("closed")

        @pytest.mark.parametrize("i", range(4))
        def test_item(i):
            with open("runs", "a") as f:
                f.write(str(i))
        """,
    )
    commands = [
        INIT,
        placement_task(["test_items.py"]),
        {"type": "run_placement_deferred", "task_id": 2, "indices": [0, 1]},
    ]
    reply = {"type": "placement_lookahead", "task_id": 2, "next_index": 2}
    if fault == "shutdown":
        run_worker(tmp_path, [*commands, SHUTDOWN], cancelled_at=(2, 1))
    else:
        replies = {
            "disconnect": [],
            "stale": [dict(reply, task_id=1)],
            "used": [dict(reply, next_index=1)],
            "duplicate": [reply, reply],
            "changed": [
                reply,
                dict(type="run_placement", task_id=3, indices=[3], next_index=None),
            ],
        }
        events, _ = run_worker(tmp_path, commands + replies[fault], fatal=True)
        assert {"type": "checkpoint", "task_id": 2, "completed": 1} in events
    expected = "01" if fault in {"duplicate", "changed"} else "0"
    assert (tmp_path / "runs").read_text() == expected + "closed"
