"""Check the installed platformdirs fixture and serial fallback."""

import json
import os
from importlib.metadata import entry_points, version
from pathlib import Path

import pytest

from .project import BURST, SERIAL, XDIST, run

requires_platformdirs = pytest.mark.skipif(
    not entry_points(group="pytest11", name="platformdirs")
    or version("platformdirs") != "4.15.1",
    reason="requires platformdirs 4.15.1",
)


@requires_platformdirs
@pytest.mark.parametrize(
    "runner", [SERIAL, XDIST, *BURST, "plugin-explicit", "native-explicit"]
)
def test_isolation_and_restoration_after_failure(tmp_path, runner):
    options = ()
    if runner.endswith("-explicit"):
        runner = runner.removesuffix("-explicit")
        options = ("--disable-plugin-autoload", "-p", "burst", "-p", "platformdirs")
    elif runner not in BURST:
        options = ("-p", "platformdirs")
    source = """
        import os
        from pathlib import Path
        import pytest
        from platformdirs import PlatformDirs
        from probe import record, wait_for

        # Autouse runs first, so this finalizer sees the class after isolation.
        @pytest.fixture(autouse=True)
        def check_restored(request):
            original = PlatformDirs.user_config_dir
            yield
            assert PlatformDirs.user_config_dir is original
            record(request, "restored")

        def test_dirs(request, tmp_path, platformdirs_isolated):
            record(request)
            assert platformdirs_isolated == tmp_path
            path = PlatformDirs("app").user_config_path
            assert path == tmp_path / "user_config" / "app"
            path.mkdir(parents=True)
            if worker := os.environ.get("PYTEST_XDIST_WORKER"):
                Path(worker).touch()
                wait_for(lambda: Path("gw0").exists() and Path("gw1").exists(),
                         "both workers must have active isolated directories")
            if Path(__file__).stem == "test_fail":
                pytest.fail("isolated failure")
    """
    files = {"test_fail.py": source, "test_pass.py": source}
    result = run(tmp_path, runner, files, *options)
    expected = [f"{name}::test_dirs" for name in files]
    result.check(1, expected)
    assert "Failed: isolated failure" in result.output
    assert "1 failed, 1 passed" in result.output
    assert sorted(e.nodeid for e in result.events if e.phase == "restored") == expected
    assert "falling back" not in result.output
    if runner != "serial":
        result.check_workers()


@requires_platformdirs
@pytest.mark.skipif(
    not entry_points(group="pytest11", name="pytest_cov")
    or version("pytest-cov") != "7.1.0",
    reason="requires pytest-cov 7.1.0",
)
@pytest.mark.parametrize("configured", [False, True])
def test_idle_platformdirs_with_active_coverage(tmp_path, monkeypatch, configured):
    for name in os.environ.copy():
        if name.startswith("COVERAGE_"):
            monkeypatch.delenv(name)
    files = {
        "app/__init__.py": "def value():\n    return 42\n",
        "test_app.py": """
            import app
            from probe import record

            def test_app(request):
                record(request)
                assert request.config.pluginmanager.hasplugin("platformdirs")
                assert app.value() == 42
        """,
    }
    if configured:
        files["pyproject.toml"] = "[tool.coverage.run]\nbranch = true\n"
    option = "--cov" if configured else "--cov=app"
    result = run(tmp_path, "plugin", files, option, "--cov-report=json")
    result.check(0, ["test_app.py::test_app"])
    report = json.loads((tmp_path / "coverage.json").read_text())
    measured = {Path(name): data for name, data in report["files"].items()}
    assert measured[Path("app/__init__.py")]["executed_lines"] == [1, 2]
    if configured:
        assert "pytest-cov configuration requires regular pytest" in result.output
        assert result.events[0].worker is None
    else:
        assert result.events[0].burst == "1"


@requires_platformdirs
@pytest.mark.parametrize(
    ("files", "options", "reason"),
    [
        (
            {"platformdirs.py": "raise AssertionError('imported local module')"},
            (),
            "local module shadows worker plugin platformdirs",
        ),
        (
            {
                "extra-1.dist-info/METADATA": "Name: extra\nVersion: 1\n",
                "extra-1.dist-info/entry_points.txt": "[pytest11]\nplatformdirs = extra\n",
                "extra.py": "raise AssertionError('imported competing entry point')",
            },
            (),
            "local entry point shadows worker plugin platformdirs",
        ),
        (
            {"conftest.py": "pytest_plugins = ['platformdirs']"},
            ("--disable-plugin-autoload", "-p", "burst"),
            # Before 9.2 pytest_plugins imports the package, not the entry point.
            "platformdirs needs -p platformdirs"
            if pytest.version_tuple >= (9, 2)
            else "unsupported pytest plugin platformdirs (platformdirs)",
        ),
    ],
)
def test_unsafe_worker_loading_stays_serial(tmp_path, files, options, reason):
    _check_fallback(tmp_path, "plugin", files, reason, *options)


@pytest.mark.parametrize(
    ("project", "release", "plugin", "reason"),
    [
        ("platformdirs", "4.15.0", "", "unsupported platformdirs version 4.15.0"),
        ("platformdirs", "4.15.2", "", "unsupported platformdirs version 4.15.2"),
        ("other", "4.15.1", "", "unsupported pytest plugin platformdirs"),
        (
            "platformdirs",
            "4.15.1",
            """
                import pytest
                @pytest.hookimpl(specname="pytest_runtest_setup")
                def pytest_alias(item): pass
            """,
            "unsupported pytest plugin platformdirs",
        ),
    ],
)
def test_unverified_plugin_stays_serial(tmp_path, project, release, plugin, reason):
    # The native launcher's python -m pytest sees this local entry point first.
    info = f"{project}-{release}.dist-info"
    files = {
        f"{info}/METADATA": f"Name: {project}\nVersion: {release}\n",
        f"{info}/entry_points.txt": "[pytest11]\nplatformdirs = platformdirs.pytest_plugin\n",
        "platformdirs/__init__.py": "",
        "platformdirs/pytest_plugin.py": plugin,
    }
    _check_fallback(tmp_path, "native", files, reason)


def _check_fallback(tmp_path, runner, files, reason, *options):
    files["test_once.py"] = """
        from probe import record
        def test_once(request): record(request)
    """
    result = run(tmp_path, runner, files, *options, trace=True)
    result.check(0, ["test_once.py::test_once"])
    assert f"falling back to regular pytest: {reason}" in result.output
    assert result.events[0].worker is None and "burst: gw" not in result.output
