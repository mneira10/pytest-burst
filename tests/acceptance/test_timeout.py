"""Why even an apparently idle pytest-timeout must stay serial."""

import signal
from importlib.metadata import entry_points, version

import pytest

from .project import BURST, SERIAL, run

pytestmark = pytest.mark.skipif(
    not entry_points(group="pytest11", name="timeout")
    or version("pytest-timeout") != "2.4.0",
    reason="requires pytest-timeout 2.4.0",
)


MARKERS = "pytest-timeout markers can arm thread timers even with --timeout=0"


def serial_timeout(tmp_path, runner, source, *args, reason):
    if runner == "serial":
        args = ("-p", "timeout", *args)
    result = run(tmp_path, runner, {"test_timer.py": source}, *args, trace=True)
    if runner in BURST:
        assert f"falling back to regular pytest: {reason}" in result.output
        assert "unknown pytest plugin timeout" not in result.output
    assert "burst: gw" not in result.output
    assert all(e.worker is None and e.burst is None for e in result.events)
    return result


@pytest.mark.skipif(
    not entry_points(group="pytest11", name="accept")
    or version("pytest-accept") != "0.3.1",
    reason="requires pytest-accept 0.3.1",
)
@pytest.mark.parametrize("runner", [SERIAL, *BURST])
def test_read_only_accept_does_not_hide_timeout(tmp_path, runner):
    source = """
        from probe import record
        def test_options(request):
            record(request)
            assert request.config.pluginmanager.hasplugin("accept")
            assert request.config._env_timeout == 180
    """
    method = "signal" if hasattr(signal, "SIGALRM") else "thread"
    result = serial_timeout(
        tmp_path,
        runner,
        source,
        "-p",
        "accept",
        "--timeout=180",
        reason=f"pytest-timeout {method} timer (180.0s default)",
    )
    result.check(0, ["test_timer.py::test_options"])
    assert "timeout: 180.0s" in result.output


@pytest.mark.parametrize("runner", [SERIAL, *BURST])
@pytest.mark.parametrize(
    ("options", "reason"),
    [
        ((), MARKERS),
        (("--timeout=0",), MARKERS),
        (
            ("--timeout=300", "--timeout-method=thread"),
            "pytest-timeout thread timer (300.0s default) can exit before fixture teardown",
        ),
    ],
)
def test_thread_timer_and_marker_override(tmp_path, runner, options, reason):
    source = """
        import threading
        import pytest
        from probe import record

        def armed():
            return any(t.name.startswith("pytest_timeout ")
                       for t in threading.enumerate())

        def test_default(request):
            record(request)
            assert armed() == bool(request.config._env_timeout)

        @pytest.fixture
        def check_cleanup(request):
            assert not armed()
            yield
            assert not armed()
            record(request, "cleaned")

        class TestMarker:
            pytestmark = getattr(pytest.mark, "time" + "out")(
                300, method="thread", func_only=True
            )

            def test_marked(self, request, check_cleanup):
                record(request)
                assert armed()
    """
    result = serial_timeout(tmp_path, runner, source, *options, reason=reason)
    result.check(
        0, ["test_timer.py::test_default", "test_timer.py::TestMarker::test_marked"]
    )
    assert [e.phase for e in result.events] == ["call", "call", "cleaned"]


@pytest.mark.parametrize("runner", [SERIAL, *BURST])
def test_fixture_marker_exits_before_teardown(tmp_path, runner):
    # Only the disposable pytest subprocess may hit pytest-timeout's os._exit(1).
    # Even full collection cannot see a mark added during fixture setup.
    source = """
        import time
        import pytest
        from probe import record

        @pytest.fixture
        def timer(request):
            request.node.add_marker(
                pytest.mark.timeout(0.5, method="thread", func_only=True)
            )
            record(request, "setup")
            yield
            record(request, "teardown")

        def test_slow(request, timer):
            record(request)
            time.sleep(5)

        def test_next(request):
            record(request)
    """
    options = ()
    if runner in BURST:
        options = (
            "--disable-plugin-autoload",
            "-p",
            "burst",
            "-p",
            "timeout",
            "--dist=loadfile",
        )
    result = serial_timeout(
        tmp_path,
        runner,
        source,
        *options,
        "-o",
        "timeout=300",
        "--timeout=0",
        reason=MARKERS,
    )
    result.check(1, ["test_timer.py::test_slow"])
    assert [e.phase for e in result.events] == ["setup", "call"]
    assert "Stack of MainThread" in result.output


@pytest.mark.parametrize("runner", [SERIAL, *BURST])
@pytest.mark.parametrize(
    "options", [("--session-timeout=0",), ("-o", "session_timeout=0", "--timeout=300")]
)
def test_session_zero_stops_after_first_item(tmp_path, runner, options):
    # An explicit zero sets the session deadline to the configuration time.
    source = """
        import time
        import pytest_timeout
        from probe import record, wait_for
        def test_first(request):
            record(request)
            expires = request.config.stash[pytest_timeout.SESSION_EXPIRE_KEY]
            wait_for(lambda: time.time() > expires, "clock did not advance")
        def test_second(request): record(request)
    """
    result = serial_timeout(
        tmp_path,
        runner,
        source,
        *options,
        reason="pytest-timeout session deadline can stop the whole run between tests",
    )
    result.check(1, ["test_timer.py::test_first"])
    assert "session-timeout: 0.0 sec exceeded" in result.output


@pytest.mark.skipif(not hasattr(signal, "SIGALRM"), reason="requires SIGALRM")
@pytest.mark.parametrize("runner", [SERIAL, *BURST])
def test_signal_failure_and_teardown(tmp_path, runner):
    source = """
        import time
        import pytest
        from probe import record

        @pytest.fixture
        def cleanup(request):
            yield
            record(request, "cleaned")

        def test_slow(request, cleanup):
            record(request)
            time.sleep(2)

        def test_next(request):
            record(request)
    """
    result = serial_timeout(
        tmp_path,
        runner,
        source,
        "-o",
        "timeout=0.2",
        "-o",
        "timeout_func_only=true",
        reason="pytest-timeout signal timer (0.2s default) can be replaced by a thread timer",
    )
    result.check(1, ["test_timer.py::test_slow", "test_timer.py::test_next"])
    assert "Timeout (>0.2s) from pytest-timeout" in result.output
    assert [e.phase for e in result.events] == ["call", "cleaned", "call"]


@pytest.mark.parametrize(
    "distribution", [None, ("other", "2.4.0"), ("pytest-timeout", "2.4.1")]
)
def test_unverified_timeout_stays_unknown(tmp_path, distribution):
    # The native launcher's python -m pytest sees this module first, even
    # when the entry point comes from the installed distribution.
    files = {
        "pytest_timeout.py": """
            import pytest
            SESSION_EXPIRE_KEY = pytest.StashKey()
            def pytest_configure(config):
                config.stash[SESSION_EXPIRE_KEY] = 1
        """,
        "test_once.py": "from probe import record\ndef test_once(request): record(request)",
    }
    if distribution:
        project, release = distribution
        info = f"{project}-{release}.dist-info"
        files[f"{info}/METADATA"] = f"Name: {project}\nVersion: {release}\n"
        files[f"{info}/entry_points.txt"] = "[pytest11]\ntimeout = pytest_timeout\n"
    result = run(tmp_path, "native", files, trace=True)
    result.check(0, ["test_once.py::test_once"])
    assert (
        "falling back to regular pytest: unknown pytest plugin timeout (pytest_timeout)"
        in result.output
    )
    assert "burst: gw" not in result.output
    assert result.events[0].worker is None
