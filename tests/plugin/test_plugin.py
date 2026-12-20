"""Subprocess coverage for the pytest11 entry point and controller boundary."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import textwrap
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

SOURCE = Path(__file__).resolve().parents[2] / "python" / "pytest_burst"


@pytest.fixture
def project(tmp_path):
    # Provide a real pytest11 entry point without installing or importing any
    # of the other Burst components, even when running against an installed wheel.
    package = tmp_path / "pytest_burst"
    package.mkdir()
    (package / "__init__.py").touch()
    for name in (
        "plugin.py",
        "_async.py",
        "_controller.py",
        "_plugins.py",
        "_randomly.py",
        "_hypothesis.py",
        "_accept.py",
    ):
        shutil.copyfile(SOURCE / name, package / name)
    (package / "preflight.py").write_text(
        "import os\n"
        "def fallback_reason(config):\n"
        "    return os.environ.get('FAKE_PREFLIGHT')\n"
        "def full_collection_reason(config):\n"
        "    return os.environ.get('FAKE_FULL_COLLECTION')\n"
    )
    info = tmp_path / "pytest_burst-0.0.dist-info"
    info.mkdir()
    (info / "METADATA").write_text("Name: pytest-burst\nVersion: 0.0\n")
    (info / "entry_points.txt").write_text("[pytest11]\nburst = pytest_burst.plugin\n")

    script = Path(__file__).with_name("coordinator.py")
    if os.name == "nt":
        executable = tmp_path / "burst.cmd"
        executable.write_text(f'@"{sys.executable}" "{script}" %*\n')
    else:
        executable = tmp_path / "burst"
        executable.write_text(f"#!{sys.executable}\n" + script.read_text())
        executable.chmod(0o755)

    def invoke(*args, autoload=False, **env):
        child_env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
        child_env.update(
            PYTHONPATH=str(tmp_path),
            PYTEST_BURST_EXECUTABLE=str(executable),
            PYTEST_XDIST_AUTO_NUM_WORKERS="4",
        )
        if not autoload:
            child_env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
            args = ("-p", "burst", *args)
        child_env.update(env)
        return subprocess.run(
            [sys.executable, "-m", "pytest", *args],
            cwd=tmp_path,
            check=False,
            env=child_env,
            capture_output=True,
            text=True,
            timeout=20,
        )

    return invoke


def check(result, expected=0):
    assert result.returncode == expected, result.stdout + result.stderr


def write_test(tmp_path, code):
    (tmp_path / "test_file.py").write_text(textwrap.dedent(code))


def request_data(tmp_path):
    return json.loads((tmp_path / "request.json").read_text())


def test_auto_and_worker_identity(project, tmp_path):
    write_test(
        tmp_path,
        """
        import os
        from pathlib import Path

        # Collection must happen only in the worker.
        assert os.environ["PYTEST_BURST_WORKER"] == "1"

        def test_worker(worker_id, testrun_uid):
            assert worker_id == os.environ["PYTEST_XDIST_WORKER"] == "gw1"
            assert testrun_uid == os.environ["PYTEST_XDIST_TESTRUNUID"]
            assert os.environ["PYTEST_XDIST_WORKER_COUNT"] == "2"
            Path("ran").write_text(testrun_uid)
    """,
    )
    result = project(
        "-n",
        "auto",
        "--dist=worksteal",
        autoload=True,
        PYTEST_XDIST_AUTO_NUM_WORKERS="2",
        PYTEST_ADDOPTS="-p no:xdist" if importlib.util.find_spec("xdist") else "",
        PYTEST_BURST_EXECUTABLE=str(tmp_path / "burst.cmd") if os.name == "nt" else "",
        PATH=os.pathsep.join((str(tmp_path), os.environ["PATH"])),
    )
    check(result)
    assert "coordinator diagnostic" in result.stderr
    assert "UserWarning" not in result.stderr
    assert "1 passed" in result.stdout
    request = request_data(tmp_path)
    assert request["python"] == sys.executable
    assert request["workers"] == 2
    assert request["dist"] == "worksteal"
    assert request["paths"] == [str(tmp_path)]
    assert request["testrun_uid"] == (tmp_path / "ran").read_text()
    assert len(request["testrun_uid"]) == 32


@pytest.mark.parametrize("workers", ["auto", "7"])
def test_config_and_selectors(project, tmp_path, workers):
    target = "test_file.py::test_value[id with spaces]"
    (tmp_path / "custom.ini").write_text(
        "[pytest]\n"
        "addopts = --dist=worksteal -m slow -q --junitxml=results.xml\n"
        "markers = slow\n"
        "norecursedirs = build vendor\n"
        "python_files = test_*.py check_*.py\n"
    )
    write_test(
        tmp_path,
        """
        import pytest

        @pytest.mark.slow
        @pytest.mark.parametrize("x", [1, 2], ids=["id with spaces", "second"])
        def test_value(x, pytestconfig, testrun_uid):
            assert x == 1
            assert pytestconfig.option.keyword == "value or absent"
            assert pytestconfig.option.markexpr == "slow"
            assert pytestconfig.getini("python_classes") == ["Check*"]
            assert pytestconfig.option.xmlpath is None
            assert testrun_uid == "shared"
    """,
    )
    result = project(
        "-c",
        "custom.ini",
        "-n" + workers,
        "--maxprocesses=2",
        target,
        "--ignore",
        "vendor",
        "--ignore-glob=tmp_*",
        "--testrunuid=shared",
        "-o",
        "python_classes=Check*",
        PYTEST_ADDOPTS="-k 'value or absent' -rA",
    )
    check(result)
    request = request_data(tmp_path)
    assert request["paths"] == [target]
    assert request["workers"] == 2
    assert request["python_files"] == ["test_*.py", "check_*.py"]
    assert request["norecursedirs"] == ["build", "vendor"]
    assert request["ignore"] == ["vendor"]
    assert request["ignore_glob"] == ["tmp_*"]
    args = request["args"]
    assert str(tmp_path / "custom.ini") in args
    assert "addopts=" in args
    assert target not in args
    assert not any(
        a.startswith(("-n", "--dist", "--maxprocesses", "--junit", "-q", "-rA"))
        for a in args
    )
    assert len(ET.parse(tmp_path / "results.xml").findall(".//testcase")) == 1


def test_testpaths_and_default_distribution(project, tmp_path):
    suite = tmp_path / "suite"
    suite.mkdir()
    (tmp_path / "pytest.ini").write_text("[pytest]\ntestpaths = suite\n")
    (suite / "test_a.py").write_text("def test_one(): pass\n")
    write_test(tmp_path, "raise AssertionError('outside testpaths')")
    check(project("--numprocesses=3"))
    request = request_data(tmp_path)
    assert request["paths"] == ["suite"]
    assert request["workers"] == 3
    assert request["dist"] == "worksteal"


@pytest.mark.parametrize("dist", ["worksteal", "loadgroup"])
def test_full_collection_keeps_explicit_placement(project, tmp_path, dist):
    write_test(tmp_path, "def test_one(): pass")
    result = project("-n2", f"--dist={dist}", FAKE_FULL_COLLECTION="project hook")
    check(result)
    assert "falling back" not in result.stderr
    assert ("for full collection (project hook)" in result.stderr) == (
        dist == "worksteal"
    )
    assert request_data(tmp_path)["dist"] == (
        "loadfile" if dist == "worksteal" else dist
    )


@pytest.mark.parametrize("args", [(), ("-n", "0", "--dist=worksteal")])
def test_serial(project, tmp_path, args):
    write_test(
        tmp_path,
        """
        def test_serial(worker_id, testrun_uid):
            assert worker_id == "master"
            assert len(testrun_uid) == 32
    """,
    )
    check(project(*args))
    assert not (tmp_path / "request.json").exists()


@pytest.mark.parametrize("autoload", [True, False])
def test_bypass_worker(project, tmp_path, autoload):
    # Simulate the controller's resolved seed when both xdist and
    # pytest-randomly can consume workerinput.
    args = ["-n2"]
    if autoload and importlib.util.find_spec("pytest_randomly"):
        args.append("--randomly-seed=0")
    write_test(
        tmp_path,
        """
        def test_identity(worker_id, testrun_uid):
            assert worker_id == "gw2"
            assert testrun_uid == "this-run"
    """,
    )
    check(
        project(
            *args,
            autoload=autoload,
            PYTEST_BURST_WORKER="1",
            PYTEST_XDIST_WORKER="gw2",
            PYTEST_XDIST_TESTRUNUID="this-run",
        )
    )
    assert not (tmp_path / "request.json").exists()


def test_controller_after_worker_import(project, tmp_path):
    # The import-time role only controls preloading. Change it before
    # dispatch in the parent, leaving the fake coordinator's worker alone.
    (tmp_path / "conftest.py").write_text(
        "import os\n"
        "if 'PYTEST_XDIST_WORKER' not in os.environ:\n"
        "    del os.environ['PYTEST_BURST_WORKER']\n"
    )
    write_test(tmp_path, "def test_worker(worker_id):\n    assert worker_id == 'gw1'")
    check(project("-n2", PYTEST_BURST_WORKER="1"))
    assert request_data(tmp_path)["workers"] == 2


@pytest.mark.parametrize(
    "args", [("-n-1",), ("-n1", "--maxprocesses=0"), ("-n", "oops")]
)
def test_invalid_count(project, tmp_path, args):
    check(project(*args), 4)
    assert not (tmp_path / "request.json").exists()


@pytest.mark.parametrize(
    ("args", "env", "reason"),
    [
        ((), {"FAKE_PREFLIGHT": "global selection hook"}, "global selection hook"),
        ((), {"FAKE_MODE": "fallback"}, "unsupported target"),
        (("-x",), {}, "maxfail"),
        (("--dist=load",), {}, "--dist=load"),
        (("--collect-only",), {}, "collect-only"),
    ],
)
def test_serial_fallback(project, tmp_path, args, env, reason):
    write_test(
        tmp_path,
        """
        from pathlib import Path
        def test_once(worker_id):
            assert worker_id == "master"
            with Path("visits").open("a") as file:
                file.write("1")
    """,
    )
    result = project("-n2", *args, **env)
    check(result)
    assert "falling back to regular pytest" in result.stderr
    assert reason in result.stderr
    assert (tmp_path / "request.json").exists() == ("FAKE_MODE" in env)
    if "--collect-only" in args:
        assert "test_once" in result.stdout
        assert not (tmp_path / "visits").exists()
    else:
        assert (tmp_path / "visits").read_text() == "1"


def test_replays_reports_through_hooks_and_junit(project, tmp_path):
    (tmp_path / "conftest.py").write_text(
        textwrap.dedent("""
        import os
        from pathlib import Path
        def record(value):
            if "PYTEST_BURST_WORKER" not in os.environ:
                with Path("hooks").open("a") as file:
                    file.write(value + "\\n")
        def pytest_runtest_logstart(nodeid, location):
            record("start:" + nodeid)
        def pytest_runtest_logreport(report):
            worker = getattr(report, "worker_id", None)
            record(f"{worker}:{report.when}:{report.outcome}")
        def pytest_runtest_logfinish(nodeid, location):
            record("finish:" + nodeid)
        def pytest_sessionfinish(session, exitstatus):
            record(f"end:{session.testscollected}:{session.testsfailed}:{exitstatus}")
    """)
    )
    write_test(
        tmp_path,
        """
        import pytest

        def test_pass(): pass

        def test_failure():
            print("captured value")
            assert 5 == 8

        @pytest.mark.skip(reason="missing optional dependency")
        def test_skip(): pass

        @pytest.mark.xfail(reason="known issue")
        def test_xfail():
            assert False

        @pytest.fixture
        def bad():
            raise ValueError("fixture failure")

        def test_error(bad): pass
    """,
    )
    result = project("-n2", "-ra", "--junit-xml=report.xml")
    check(result, 1)
    for text in (
        "1 failed",
        "1 passed",
        "1 skipped",
        "1 xfailed",
        "1 error",
        "captured value",
        "assert 5 == 8",
        "missing optional dependency",
        "known issue",
        "fixture failure",
    ):
        assert text in result.stdout
    events = (tmp_path / "hooks").read_text().splitlines()
    assert events[:5] == [
        "start:test_file.py::test_pass",
        "gw1:setup:passed",
        "gw1:call:passed",
        "gw1:teardown:passed",
        "finish:test_file.py::test_pass",
    ]
    assert events[-1] == "end:5:2:1"
    suite = ET.parse(tmp_path / "report.xml").find("testsuite")
    assert suite.get("tests") == "5"
    assert suite.get("failures") == "1"
    assert suite.get("errors") == "1"
    assert suite.get("skipped") == "2"


def test_collection_error(project, tmp_path):
    write_test(tmp_path, "raise ValueError('broken import')")
    result = project("-n2", "--junitxml=report.xml")
    check(result, 2)
    assert "broken import" in result.stdout
    assert ET.parse(tmp_path / "report.xml").find(".//error") is not None


def test_empty_selection(project, tmp_path):
    write_test(tmp_path, "def test_unselected(): assert False")
    check(project("-n2", "-k", "missing"), 5)


@pytest.mark.skipif(
    not hasattr(pytest.ExitCode, "MAX_WARNINGS_ERROR"), reason="requires pytest 9.1+"
)
@pytest.mark.parametrize("args", [("--max-warnings=0",), ("-o", "max_warnings=0")])
def test_warning_limit_falls_back(project, tmp_path, args):
    write_test(
        tmp_path, "import warnings\ndef test_warning(): warnings.warn('warning')"
    )
    result = project("-n2", *args)
    check(result, 6)
    assert "--max-warnings" in result.stderr
    assert not (tmp_path / "request.json").exists()


@pytest.mark.parametrize(
    ("mode", "message", "status"),
    [
        ("error", "worker disappeared", 3),
        ("invalid", "controller failed", 3),
        ("crash", "without a finished event", 3),
        ("late", "after work started", 3),
        ("dirty", "did not exit cleanly", 3),
        ("dropped", "0 final reports for 1 selected", 3),
        ("usage", "exit status 4", 4),
    ],
)
def test_fail_closed(project, tmp_path, mode, message, status):
    write_test(tmp_path, "from pathlib import Path\nPath('imported').touch()")
    result = project("-n2", FAKE_MODE=mode)
    check(result, status)
    assert message in result.stdout + result.stderr
    assert not (tmp_path / "imported").exists()


def test_missing_executable(project, tmp_path):
    result = project("-n2", PYTEST_BURST_EXECUTABLE=str(tmp_path / "missing"))
    check(result, 3)
    assert "missing" in result.stdout + result.stderr


@pytest.mark.skipif(os.name != "posix", reason="POSIX signals")
def test_sigint_shuts_down_coordinator(project, tmp_path):
    result = project("-n2", FAKE_MODE="interrupt")
    check(result, 2)
    assert (tmp_path / "cancelled").exists()


@pytest.mark.parametrize("args", [(), ("-p", "xdist"), ("-p", "burst")])
def test_ambiguous_plugins_in_either_order(project, tmp_path, args):
    pytest.importorskip("xdist")
    result = project(*args, "-n2", "--dist=worksteal", autoload=True)
    check(result, 4)
    assert "-p no:xdist" in result.stderr
    assert "-p no:burst" in result.stderr
    assert not (tmp_path / "request.json").exists()


@pytest.mark.parametrize("disabled", ["burst", "xdist"])
def test_select_plugin(project, tmp_path, disabled):
    pytest.importorskip("xdist")
    write_test(
        tmp_path,
        """
        import os
        def test_worker(worker_id, testrun_uid):
            assert worker_id == os.environ["PYTEST_XDIST_WORKER"]
            assert testrun_uid == os.environ["PYTEST_XDIST_TESTRUNUID"]
    """,
    )
    result = project("-p", f"no:{disabled}", "-n2", "--dist=worksteal", autoload=True)
    check(result)
    assert "1 passed" in result.stdout
    assert (tmp_path / "request.json").exists() == (disabled == "xdist")
