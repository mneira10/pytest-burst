"""Exercise project coverage files with the installed plugins and launchers."""

import json
import os
import shutil
import site
import sysconfig
import venv
from contextlib import closing
from importlib.metadata import entry_points, version
from pathlib import Path

import pytest

from . import project
from .project import BURST, SERIAL, XDIST, run

pytestmark = pytest.mark.skipif(
    not entry_points(group="pytest11", name="pytest_cov")
    or not version("pytest-cov").startswith(("7.0.", "7.1.")),
    reason="requires pytest-cov 7.0 or 7.1",
)


@pytest.fixture(autouse=True)
def isolated_coverage(tmp_path, monkeypatch):
    for key in os.environ.copy():
        if key.startswith("COVERAGE_"):
            monkeypatch.delenv(key)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    for key in ("TMPDIR", "TEMP", "TMP"):
        monkeypatch.setenv(key, str(scratch))
    yield
    assert not list(scratch.glob("pytest-burst-cov-*"))
    assert not list(tmp_path.rglob(".coverage.*"))


@pytest.fixture(scope="module")
def installed_package(tmp_path_factory):
    # A synthetic src-layout package installed into a disposable site-packages.
    # Use the same installed test tools without writing to their environment.
    root = tmp_path_factory.mktemp("installed")
    venv.create(root, symlinks=os.name != "nt", with_pip=False)
    packages = next(
        Path(p)
        for p in site.getsitepackages([str(root)])
        if Path(p).name == "site-packages"
    )
    (packages / "tools.pth").write_text(sysconfig.get_path("purelib") + "\n")
    package = packages / "dateutil"
    package.mkdir()
    (package / "__init__.py").write_text("installed = True\n")
    (package / "sample.py").write_text(
        "def value():\n    return 42\ndef missed():\n    return 0\n"
    )
    scripts = root / ("Scripts" if os.name == "nt" else "bin")
    binary = "burst.exe" if os.name == "nt" else "burst"
    shutil.copy2(Path(sysconfig.get_path("scripts")) / binary, scripts)
    return package, scripts


def _plugins(runner):
    return () if runner in BURST else ("-p", "pytest_cov")


@pytest.mark.parametrize("runner", [SERIAL, XDIST, *BURST])
def test_installed_package_with_tox_config(
    tmp_path, monkeypatch, installed_package, runner
):
    from coverage import CoverageData

    package, scripts = installed_package
    command = project._command

    def in_venv(mode, args):
        cmd, env = command(mode, args)
        env["VIRTUAL_ENV"] = str(scripts.parent)
        env["PATH"] = str(scripts) + os.pathsep + env["PATH"]
        if mode == "native":
            cmd[0] = str(scripts / Path(cmd[0]).name)
        else:
            python = scripts / ("python.exe" if os.name == "nt" else "python")
            cmd[:1] = [str(python), "-m", "pytest"]
        return cmd, env

    monkeypatch.setattr(project, "_command", in_venv)
    files = {
        "tox.ini": """
            [coverage:run]
            source = dateutil
            [coverage:report]
            skip_covered = True
            show_missing = True
        """,
        "src/dateutil/__init__.py": "raise AssertionError('imported checkout')",
        "tests/test_sample.py": """
            from probe import record
            def test_value(request, cov):
                record(request)
                from dateutil import sample
                assert sample.value() == 42
                assert cov.config.source == ["dateutil"]
                assert request.config.option.cov_config == "tox.ini"
                assert request.config.option.cov_source == ["dateutil"]
        """,
        "docs/test_docs.py": """
            from probe import record
            def test_docs(request):
                record(request)
                import dateutil
                assert dateutil.installed
        """,
    }
    result = run(
        tmp_path,
        runner,
        files,
        *_plugins(runner),
        "tests",
        "docs",
        "--cov-config=tox.ini",
        "--cov=dateutil",
    )
    result.check(
        0, ["tests/test_sample.py::test_value", "docs/test_docs.py::test_docs"]
    )
    if runner != "serial":
        result.check_workers()
    assert "falling back" not in result.output
    assert "module-not-imported" not in result.output
    assert result.output.count("tests coverage") == 1
    assert "Missing" in result.output and "sample.py" in result.output
    assert "1 file skipped due to complete coverage" in result.output
    with closing(CoverageData(basename=str(tmp_path / ".coverage"))) as data:
        data.read()
        assert not data.has_arcs()
        # Windows site paths can spell Lib as lib. Query coverage.py using
        # its exact database keys, then compare paths with filesystem semantics.
        names = data.measured_files()
        assert len(names) == 2
        measured = {Path(name): set(data.lines(name)) for name in names}
        assert measured == {
            package / "__init__.py": {1},
            package / "sample.py": {1, 2, 3},
        }


@pytest.mark.parametrize("runner", [SERIAL, XDIST, *BURST])
def test_configured_roots_and_report_threshold(tmp_path, runner):
    from coverage import CoverageData

    files = {
        "pyproject.toml": """
            [tool.pytest.ini_options]
            addopts = "--cov --cov-report=term --cov-report=json --cov-report=xml"
            [tool.coverage.run]
            source = ["app", "other"]
            branch = true
            omit = ["app/unmeasured.py"]
            [tool.coverage.report]
            omit = ["app/hidden.py"]
            exclude_also = ["omit from counts"]
            precision = 2
            fail_under = 100
            [tool.coverage.json]
            output = "report.json"
            [tool.coverage.xml]
            output = "report.xml"
        """,
        "app/__init__.py": """
            def choose(flag):
                if flag:
                    return 1
                return 2

            def missed():
                return 0
            def excluded():  # omit from counts
                return 0
        """,
        "app/unmeasured.py": "value = 1",
        "app/hidden.py": "value = 2",
        "other/__init__.py": "def value():\n    return 2",
    }
    for name, flag in (("one", True), ("two", False)):
        files[f"test_{name}.py"] = f"""
            import os
            from pathlib import Path
            from probe import record
            from app import choose, hidden, unmeasured
            from other import value

            def test_selected(request, cov):
                record(request)
                assert request.config.option.cov_source == [True]
                assert request.config.option.cov_branch is None
                assert cov.config.source == ["app", "other"] and cov.config.branch
                assert cov.config.run_omit == ["app/unmeasured.py"]
                if os.getenv("PYTEST_BURST_WORKER"):
                    db = Path(cov.config.data_file)
                    assert db.parent.name.startswith("pytest-burst-cov-")
                    assert db.name == os.environ["PYTEST_XDIST_WORKER"]
                    assert not any(Path(p).exists() for p in (".coverage", "report.json", "report.xml"))
                assert choose({flag}) == (1 if {flag} else value())

            def test_deselected():
                assert False
        """
    result = run(tmp_path, runner, files, *_plugins(runner), "-k", "not deselected")
    result.check(1, ["test_one.py::test_selected", "test_two.py::test_selected"])
    if runner != "serial":
        result.check_workers()
    assert "falling back" not in result.output
    assert "2 passed" in result.output
    assert result.output.count("Coverage failure:") == 1
    assert result.output.count("fail-under=100.00") == 1
    assert (tmp_path / "report.xml").is_file()
    report = json.loads((tmp_path / "report.json").read_text())
    measured = {Path(path): details for path, details in report["files"].items()}
    assert set(measured) == {Path("app/__init__.py"), Path("other/__init__.py")}
    app = measured[Path("app/__init__.py")]
    assert app["missing_lines"] == [8]
    assert app["excluded_lines"] == [9, 10]
    assert report["totals"]["covered_branches"] == 2
    with closing(CoverageData(basename=str(tmp_path / ".coverage"))) as data:
        data.read()
        assert data.has_arcs()
        assert {(3, 4), (3, 5)} <= set(data.arcs(str(tmp_path / "app/__init__.py")))
        assert data.lines(str(tmp_path / "app/hidden.py")) == [1]
        assert data.lines(str(tmp_path / "app/unmeasured.py")) is None


@pytest.mark.parametrize("runner", BURST)
def test_project_branches_with_html_and_test_contexts(tmp_path, runner):
    from coverage import CoverageData, env

    files = {
        "settings.ini": """
            [run]
            source = app
            branch = True
            [html]
            directory = by-test
            show_contexts = True
        """,
        "app/__init__.py": "def choose(flag):\n    if flag:\n        return 1\n    return 2",
    }
    nodes = []
    for side in ("left", "right"):
        nodes.append(f"test_{side}.py::test_choose")
        files[f"test_{side}.py"] = f"""
            import os
            from pathlib import Path
            from probe import record, wait_for
            from app import choose

            def test_choose(request, cov):
                record(request)
                assert request.config.option.cov_context == "test"
                assert request.config.option.cov_config == "settings.ini"
                assert request.config.option.cov_source == [True]
                assert request.config.option.cov_branch is None and cov.config.branch
                if os.environ.get("PYTEST_BURST_WORKER"):
                    worker = os.environ["PYTEST_XDIST_WORKER"]
                    db = Path(cov.get_data().data_filename())
                    assert db.parent.name.startswith("pytest-burst-cov-")
                    assert db.name == worker
                    assert not Path(".coverage").exists() and not Path("by-test").exists()
                    Path(worker).touch()
                    wait_for(lambda: Path("gw0").exists() and Path("gw1").exists(),
                             "need two workers")
                assert choose({side == "left"}) == {1 if side == "left" else 2}
        """
    result = run(
        tmp_path,
        runner,
        files,
        "--cov-config=settings.ini",
        "--cov",
        "--cov-context=test",
        "--cov-report=html",
        trace=True,
    )
    result.check(0, nodes)
    assert result.output.count("Coverage HTML written to dir by-test") == 1
    assert (tmp_path / "by-test/index.html").is_file()
    if env.SYSMON_DEFAULT:
        assert "sysmon is unsupported" in result.output
        assert "burst: gw" not in result.output and all(
            e.worker is None for e in result.events
        )
        return

    result.check_workers()
    assert "falling back" not in result.output
    runs = [f"{node}|run" for node in nodes]
    with closing(CoverageData(basename=str(tmp_path / ".coverage"))) as data:
        data.read()
        assert data.has_arcs()
        contexts = data.contexts_by_lineno(str(tmp_path / "app/__init__.py"))
        assert set(contexts[2]) == set(runs)
        assert contexts[3] == [runs[0]]
        assert contexts[4] == [runs[1]]
    html = "".join(
        path.read_text(encoding="utf-8")
        for path in (tmp_path / "by-test").glob("*.html")
    )
    assert all(run_id in html for run_id in runs)


@pytest.mark.parametrize("runner", [SERIAL, XDIST, *BURST])
def test_cli_overrides_survive_an_ordinary_failure(tmp_path, runner):
    files = {
        "pytest.ini": "[pytest]\npythonpath = src",
        ".coveragerc": """
            [run]
            branch = False
            source = unused
            [report]
            fail_under = 100
        """,
        "src/libsample/__init__.py": """
            def check(flag):
                if flag:
                    return True
                return False
        """,
        "unused/__init__.py": "missing = 1",
        "test_value.py": """
            from probe import record
            def test_value(request, cov):
                record(request)
                from libsample import check
                assert cov.config.source == ["libsample"]
                assert cov.config.branch
                assert check(True)
                assert False, "ordinary failure"
        """,
    }
    result = run(
        tmp_path,
        runner,
        files,
        *_plugins(runner),
        "--cov=libsample",
        "--cov-branch",
        "--cov-report=json",
        "--cov-fail-under=5",
    )
    result.check(1, ["test_value.py::test_value"])
    assert "ordinary failure" in result.output
    assert "falling back" not in result.output
    if runner != "serial":
        assert result.events[0].worker
    assert "Required test coverage of 5% reached" in result.output
    report = json.loads((tmp_path / "coverage.json").read_text())
    assert set(map(Path, report["files"])) == {Path("src/libsample/__init__.py")}
    assert report["totals"]["missing_branches"] == 1


@pytest.mark.parametrize("runner", BURST)
def test_ambiguous_package_is_serial(tmp_path, runner):
    files = {
        "pytest.ini": "[pytest]\npythonpath = src extra",
        "setup.cfg": "[coverage:run]\nsource = libsample",
        "src/libsample/__init__.py": "selected = True",
        "extra/libsample/__init__.py": "raise AssertionError('wrong package')",
        "test_one.py": """
            from probe import record
            def test_one(request):
                record(request)
                import libsample
                assert libsample.selected
        """,
    }
    result = run(tmp_path, runner, files, "--cov", "--cov-report=json", trace=True)
    result.check(0, ["test_one.py::test_one"])
    assert "falling back to regular pytest: pytest-cov" in result.output
    assert "burst: gw" not in result.output and result.events[0].worker is None
    assert (tmp_path / "coverage.json").is_file()


@pytest.mark.parametrize("when", ["startup", "test"])
def test_worker_drift_never_publishes_or_retries(tmp_path, when):
    files = {
        "app/__init__.py": "value = 1",
        ".coveragerc": "[run]\nsource = app\nbranch = True",
        "test_drift.py": """
            from probe import record
            import app
            def test_drift(request, cov):
                record(request)
                cov.set_option("run:omit", ["app/*"])
        """,
    }
    if when == "startup":
        files["conftest.py"] = """
            import os
            from coverage import Coverage
            if os.environ.get("PYTEST_BURST_WORKER"):
                Coverage.current().set_option("run:branch", False)
        """
    result = run(tmp_path, "plugin", files, "--cov", "--cov-report=json")
    result.check(3, [] if when == "startup" else ["test_drift.py::test_drift"])
    assert all(event.worker for event in result.events)
    assert "falling back" not in result.output
    assert "tests coverage" not in result.output
    assert not (tmp_path / "coverage.json").exists()
    assert not (tmp_path / ".coverage").exists()


@pytest.mark.parametrize("case", ["outside", "symlink", "plugin"])
def test_unsupported_project_keeps_the_real_collector(tmp_path, case):
    root = tmp_path / "project"
    root.mkdir()
    config = "settings.ini"
    files = {
        "app/__init__.py": "value = 1",
        "test_once.py": """
            from probe import record
            def test_once(request, cov):
                record(request)
                import app
                assert cov.config.branch
                assert app.value == 1
        """,
    }
    settings = "[run]\nsource = app\nbranch = True\n"
    if case == "plugin":
        files[config] = settings + "plugins = cov_helper\n"
        files["cov_helper.py"] = """
            from pathlib import Path
            def coverage_init(reg, options):
                Path("plugin-loaded").touch()
        """
    elif case == "outside":
        config = "../settings.ini"
        (tmp_path / "settings.ini").write_text(settings)
    else:
        (root / "actual.ini").write_text(settings)
        try:
            (root / config).symlink_to("actual.ini")
        except OSError as exc:
            pytest.skip(f"cannot create symlink: {exc}")
    result = run(
        root,
        "native",
        files,
        "--cov",
        f"--cov-config={config}",
        "--cov-report=json",
        trace=True,
    )
    result.check(0, ["test_once.py::test_once"])
    assert "falling back to regular pytest: pytest-cov" in result.output
    assert "burst: gw" not in result.output and result.events[0].worker is None
    assert (root / "coverage.json").is_file()
    if case == "plugin":
        assert (root / "plugin-loaded").is_file()
