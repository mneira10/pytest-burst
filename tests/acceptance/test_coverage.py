"""Compare installed pytest-cov reports, measured data and exits with serial pytest."""

import json
import os
from contextlib import closing
from importlib.metadata import entry_points, version

import pytest

from .project import run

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


def _test(side):
    return f"""
        import os
        from pathlib import Path
        from coverage import Coverage
        from probe import record, wait_for
        from app.choose import choose

        def test_selected(request, cov):
            record(request)
            assert cov is Coverage.current()
            if worker := os.environ.get("PYTEST_XDIST_WORKER"):
                assert request.config.option.cov_source == ["app"]
                assert not request.config.option.cov_report
                assert request.config.option.cov_fail_under is None
                Path(worker).touch()
                wait_for(lambda: Path("gw0").exists() and Path("gw1").exists(),
                         "need different workers for the two branches")
            from app.{side} import value
            assert choose({side == "left"}) == value()

        def test_deselected():
            assert False
    """


@pytest.mark.parametrize(
    ("runner", "status"),
    [("plugin", 0), ("native", 1)],
)
def test_combined_data_reports_and_threshold(tmp_path, runner, status):
    from coverage import CoverageData

    files = {
        "conftest.py": """
            import atexit
            import os
            from pathlib import Path

            if worker := os.environ.get("PYTEST_XDIST_WORKER"):
                # Workers exit before the controller is allowed to report.
                @atexit.register
                def check_outputs():
                    if any(Path(p).exists() for p in (".coverage", "out.json", "out.xml")):
                        Path("early-output").touch()
            else:
                from app import startup
        """,
        "app/__init__.py": "",
        "app/startup.py": "controller_only = True",
        "app/choose.py": "def choose(flag):\n    if flag:\n        return 1\n    return 2",
        "app/left.py": "def value():\n    return 1",
        "app/right.py": "def value():\n    return 2",
        "test_a.py": _test("left"),
        "test_b.py": _test("right"),
    }
    options = [
        "--cov=app",
        "--cov-branch",
        "--cov-report=term-missing",
        "--cov-report=json:out.json",
        "--cov-report=xml:out.xml",
        "--cov-precision=2",
        "--cov-fail-under=100",
    ]
    if status:
        files["app/uncovered.py"] = "never_imported = True"
        files["pytest.ini"] = "[pytest]\naddopts = " + " ".join(options)
        options = []
    reports = []
    for mode in ("serial", runner):
        project = tmp_path / mode
        args = []
        if mode == "serial":
            args = ["-p", "pytest_cov"]
        elif mode == "native":
            args = ["--disable-plugin-autoload", "-p", "pytest_cov", "--dist=loadfile"]
        result = run(project, mode, files, *args, *options, "-k", "not deselected")
        result.check(status, ["test_a.py::test_selected", "test_b.py::test_selected"])
        if mode != "serial":
            result.check_workers()
        assert "falling back" not in result.output
        assert "No data was collected" not in result.output
        assert not (project / "early-output").exists()
        for message in (
            "tests coverage",
            "Coverage JSON written",
            "Coverage XML written",
            "Required test coverage of 100%",
        ):
            assert result.output.count(message) == 1
        assert ("Coverage failure" in result.output) == bool(status)
        assert (project / "out.xml").is_file()
        report = json.loads((project / "out.json").read_text())
        reports.append((report["files"], report["totals"]))
        with closing(CoverageData(basename=str(project / ".coverage"))) as data:
            data.read()
            assert data.has_arcs()
            for side in ("left", "right"):
                assert 2 in data.lines(str(project / f"app/{side}.py"))
            assert {(2, 3), (2, 4)} <= set(data.arcs(str(project / "app/choose.py")))
            assert data.lines(str(project / "app/startup.py")) == [1]
    assert reports[0] == reports[1]


def test_streaming_keeps_measuring_and_honors_no_cover(tmp_path):
    files = {
        "app/__init__.py": "def ignored():\n    pass",
        "test_skip.py": """
            import pytest
            import app
            from probe import record

            @pytest.mark.no_cover
            def test_mark(request):
                record(request)
                app.ignored()

            def test_fixture(request, no_cover):
                record(request)
                app.ignored()
        """,
    }
    expected = ["test_skip.py::test_mark", "test_skip.py::test_fixture"]
    # At least one of the two workers must run a second measured file.
    for name in ("one", "two", "three"):
        files[f"app/{name}.py"] = "def hit():\n    return 42"
        files[f"test_{name}.py"] = f"""
            from probe import record
            from app.{name} import hit
            def test_hit(request):
                record(request)
                assert hit() == 42
        """
        expected.append(f"test_{name}.py::test_hit")
    options = ["--cov=app", "--cov-report=json"]
    if entry_points(group="pytest11", name="randomly"):
        options.append("--randomly-dont-reorganize")
    result = run(tmp_path, "plugin", files, *options)
    result.check(0, expected)
    assert "switching from --dist=worksteal" not in result.output
    assert all(event.worker for event in result.events)
    report = json.loads((tmp_path / "coverage.json").read_text())
    initializer = os.path.join("app", "__init__.py")
    assert report["files"][initializer]["missing_lines"] == [2]
    assert report["totals"]["missing_lines"] == 1


@pytest.mark.parametrize("hide", [False, True])
def test_ordinary_failure_still_saves_data(tmp_path, hide):
    files = {
        "app/__init__.py": "def fail():\n    assert False",
        "test_fail.py": """
            import app
            from probe import record
            def test_fail(request):
                record(request)
                app.fail()
        """,
    }
    args = ["--no-cov-on-fail"] if hide else []
    result = run(tmp_path, "native", files, "--cov=app", *args)
    result.check(1, ["test_fail.py::test_fail"])
    assert result.events[0].worker
    assert (tmp_path / ".coverage").is_file()
    assert ("tests coverage" in result.output) != hide
    if not hide:
        assert "100%" in result.output.split("tests coverage")[-1]


@pytest.mark.parametrize(
    "damage",
    [
        "os._exit(23)",
        "cov.stop()",
        "cov.save = lambda: None",
        "cov.save = lambda: Path(cov.config.data_file).write_bytes(b'bad data')",
    ],
)
def test_incomplete_worker_data_is_fatal(tmp_path, damage):
    files = {
        "app/__init__.py": "measured = True",
        "test_error.py": f"""
            import os
            from pathlib import Path
            from probe import record
            import app
            def test_error(request, cov):
                record(request)
                {damage}
        """,
    }
    result = run(
        tmp_path,
        "plugin",
        files,
        "--cov=app",
        "--cov-fail-under=1",
        "--cov-report=json",
        "--cov-report=term",
    )
    result.check(3, ["test_error.py::test_error"])
    assert result.events[0].worker
    assert "tests coverage" not in result.output
    assert "Required test coverage" not in result.output
    assert not (tmp_path / "coverage.json").exists()
    assert not (tmp_path / ".coverage").exists()


@pytest.mark.parametrize(
    ("options", "extra"),
    [
        ("--cov=.", {}),
        ("--cov", {}),
        ("--cov=app --cov-append", {}),
        ("--cov=app --cov=app", {}),
        ("--cov=app --cov-context=test", {}),
        ("--cov=app --cov-report=html", {}),
        ("--cov=app", {".coveragerc": "[run]\nrelative_files = True"}),
        ("--cov=app", {".coveragerc": "[run]\nparallel = True"}),
        ("--cov=app", {".coveragerc": "[run]\ndata_file = .custom"}),
        ("--cov=app", {".coveragerc": "[run]\ncontext = local"}),
        ("--cov=app", {".coveragerc": "[run]\ndynamic_context = test_function"}),
        ("--cov=app", {".coveragerc": "[run]\ncore = ctrace"}),
        ("--cov=app", {".coveragerc": "[run]\nomit = $PYTEST_XDIST_WORKER"}),
        ("--cov=app", {".coveragerc": "[paths]\nsource = app, */app"}),
        ("--cov", {".coveragerc": "[run]\nsource = app, ."}),
        ("--cov", {".coveragerc": "[run]\nsource = app, app"}),
        ("--cov", {".coveragerc": "[run]\nsource = app, missing_package"}),
        ("--cov --cov=app", {".coveragerc": "[run]\nsource = app"}),
        (
            "--cov=app",
            {
                ".coveragerc": "[run]\nbranch = True",
                "conftest.py": """
                    from pathlib import Path
                    Path(".coveragerc").write_text("[run]\\nbranch = False")
                """,
            },
        ),
        ("--cov=app", {"coverage.py": "raise AssertionError('worker-only shadow')"}),
        (
            "--cov=app",
            {
                "conftest.py": """
                    import pytest

                    def pytest_configure(config):
                        pm = config.pluginmanager
                        plugin = pm.unregister(name="_cov")
                        @pytest.hookimpl(specname="pytest_runtest_setup")
                        def pytest_extra(item):
                            pass
                        plugin.pytest_extra = pytest_extra
                        pm.register(plugin, "_cov")
                """,
            },
        ),
    ],
)
def test_unsafe_coverage_falls_back_before_dispatch(tmp_path, options, extra):
    files = {
        "pytest.ini": f"[pytest]\naddopts = {options} --cov-report=json",
        "app/__init__.py": "measured = True",
        "test_once.py": "import app\nfrom probe import record\ndef test_once(request): record(request)",
        **extra,
    }
    result = run(tmp_path, "plugin", files, trace=True)
    result.check(0, ["test_once.py::test_once"])
    assert "falling back to regular pytest: pytest-cov" in result.output
    assert "burst: gw" not in result.output
    assert result.events[0].worker is None
    assert (tmp_path / "coverage.json").is_file()


def test_competing_worker_entry_point_falls_back_before_import(tmp_path):
    files = {
        "extra-1.dist-info/METADATA": "Name: extra\nVersion: 1\n",
        "extra-1.dist-info/entry_points.txt": "[pytest11]\npytest_cov = extra\n",
        "extra.py": "raise AssertionError('imported the competing entry point')",
        "app/__init__.py": "measured = True",
        "test_once.py": "import app\nfrom probe import record\ndef test_once(request): record(request)",
    }
    result = run(
        tmp_path, "plugin", files, "--cov=app", "--cov-report=json", trace=True
    )
    result.check(0, ["test_once.py::test_once"])
    assert "local entry point shadows worker plugin pytest_cov" in result.output
    assert "burst: gw" not in result.output
    assert result.events[0].worker is None
    assert (tmp_path / "coverage.json").is_file()
