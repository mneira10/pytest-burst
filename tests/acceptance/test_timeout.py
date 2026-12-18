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


def serial_timeout(tmp_path, runner, source, *args):
    if runner == "serial":
        args = ("-p", "timeout", *args)
    result = run(tmp_path, runner, {"test_timer.py": source}, *args, trace=True)
    if runner in BURST:
        assert (
            "falling back to regular pytest: unknown pytest plugin timeout"
            in result.output
        )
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
    result = serial_timeout(tmp_path, runner, source, "-p", "accept", "--timeout=180")
    result.check(0, ["test_timer.py::test_options"])
    assert "timeout: 180.0s" in result.output


@pytest.mark.parametrize("runner", [SERIAL, *BURST])
@pytest.mark.parametrize(
    "options", [(), ("--timeout=0",), ("--timeout=300", "--timeout-method=thread")]
)
def test_thread_timer_and_marker_override(tmp_path, runner, options):
    # Never expire a thread timer. The plugin would call os._exit(1).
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
    result = serial_timeout(tmp_path, runner, source, *options)
    result.check(
        0, ["test_timer.py::test_default", "test_timer.py::TestMarker::test_marked"]
    )
    assert [e.phase for e in result.events] == ["call", "call", "cleaned"]


@pytest.mark.parametrize("runner", [SERIAL, *BURST])
def test_session_zero_stops_after_first_item(tmp_path, runner):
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
    result = serial_timeout(tmp_path, runner, source, "--session-timeout=0")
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
        tmp_path, runner, source, "-o", "timeout=0.2", "-o", "timeout_func_only=true"
    )
    result.check(1, ["test_timer.py::test_slow", "test_timer.py::test_next"])
    assert "Timeout (>0.2s) from pytest-timeout" in result.output
    assert [e.phase for e in result.events] == ["call", "cleaned", "call"]
