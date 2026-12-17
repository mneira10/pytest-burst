"""Optional comparisons with real pytest11 entry points in the test environment."""

from importlib.metadata import entry_points

import pytest

from .project import BURST, SERIAL, XDIST, run

PLUGINS = ("pytest_mock", "faker", "pytest_cov")
EXPLICIT = tuple(part for name in PLUGINS for part in ("-p", name))


@pytest.mark.skipif(
    not all(entry_points(group="pytest11", name=name) for name in PLUGINS),
    reason="requires pytest-mock, Faker and pytest-cov",
)
@pytest.mark.parametrize(
    "runner", [SERIAL, XDIST, *BURST, "plugin-explicit", "native-explicit"]
)
def test_installed_fixture_providers(tmp_path, runner):
    # The baseline harness disables autoload. Explicit loading must reach
    # Burst's workers too, including when the project's addopts disables it.
    options = ()
    if runner.endswith("-explicit"):
        runner = runner.removesuffix("-explicit")
        options = ("--disable-plugin-autoload", "-p", "burst", *EXPLICIT)
    elif runner not in BURST:
        options = EXPLICIT
    source = """
        import os
        from pathlib import Path
        import pytest
        from probe import record, wait_for

        @pytest.mark.no_cover
        def test_fixtures(request, faker, mocker, cov):
            assert cov is None
            send = mocker.Mock()
            value = faker.name()
            send(value)
            send.assert_called_once_with(value)
            record(request)
            worker = os.environ.get("PYTEST_XDIST_WORKER")
            if worker:
                Path(worker).touch()
                wait_for(lambda: Path("gw0").exists() and Path("gw1").exists(),
                         "fixture did not run on both workers")
    """
    result = run(
        tmp_path,
        runner,
        {"test_a.py": source, "test_b.py": source},
        *options,
        "--strict-markers",
        "-o",
        "mock_traceback_monkeypatch=false",
    )
    result.check(0, ["test_a.py::test_fixtures", "test_b.py::test_fixtures"])
    assert "falling back" not in result.output
    if runner != "serial":
        result.check_workers()


@pytest.mark.skipif(
    not entry_points(group="pytest11", name="pytest_mock"),
    reason="requires pytest-mock",
)
def test_worker_only_plugin_shadow_falls_back_before_import(tmp_path):
    files = {
        "pytest_mock.py": "raise AssertionError('local plugin was imported')",
        "test_ok.py": "from probe import record\ndef test_ok(request): record(request)",
    }
    result = run(tmp_path, "plugin", files, trace=True)
    result.check(0, ["test_ok.py::test_ok"])
    assert "local module shadows worker plugin pytest_mock" in result.output
    assert "burst: gw" not in result.output
    assert result.events[0].worker is None


@pytest.mark.skipif(
    not entry_points(group="pytest11", name="pytest_cov"), reason="requires pytest-cov"
)
@pytest.mark.parametrize("runner", BURST)
@pytest.mark.parametrize(
    ("options", "status"),
    [
        ("--cov=app --cov-report=xml:report.xml --cov-fail-under=100", 1),
        ("--cov-fail-under=0", 0),
    ],
)
def test_coverage_options_stay_serial_and_effective(tmp_path, runner, options, status):
    files = {
        "pytest.ini": f"[pytest]\naddopts = {options}\n",
        "app.py": "def untested():\n    return 1\n",
        "test_cov.py": """
            import app
            from probe import record
            def test_once(request): record(request)
        """,
    }
    result = run(tmp_path, runner, files, trace=True)
    result.check(status, ["test_cov.py::test_once"])
    assert "falling back to regular pytest: pytest-cov" in result.output
    assert "burst: gw" not in result.output
    assert result.events[0].worker is None
    if status:
        assert (tmp_path / "report.xml").is_file()
        assert "100%" in result.output
