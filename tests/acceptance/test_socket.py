"""Exercise pytest-socket's real guards without contacting an external host."""

from importlib.metadata import entry_points

import pytest

from .project import BURST, SERIAL, run

requires_socket = pytest.mark.skipif(
    not entry_points(group="pytest11", name="socket"), reason="requires pytest-socket"
)


@requires_socket
@pytest.mark.parametrize("runner", [SERIAL, *BURST])
@pytest.mark.parametrize("explicit", [False, True])
def test_socket_policy_in_both_workers(tmp_path, runner, explicit):
    options = ["--strict-markers"]
    addopts = "--disable-socket"
    if explicit:
        addopts = "--disable-plugin-autoload -p socket"
        options += ["--disable-socket", "--allow-unix-socket"]
        if runner in BURST:
            options += ["-p", "burst"]
    elif runner == "serial":
        options += ["-p", "socket"]

    source = f"""
        import os
        import socket
        from pathlib import Path
        import pytest
        from pytest_socket import SocketBlockedError
        from probe import record, wait_for

        @pytest.mark.enable_socket
        def test_enabled(request):
            record(request)
            socket.socket().close()

        def test_fixture(request, socket_enabled):
            record(request)
            socket.socket().close()

        def test_blocked(request):
            record(request)
            with pytest.raises(SocketBlockedError):
                socket.socket()
            if hasattr(socket, "AF_UNIX"):
                if {explicit}:
                    socket.socket(socket.AF_UNIX).close()
                else:
                    with pytest.raises(SocketBlockedError):
                        socket.socket(socket.AF_UNIX)
            if worker := os.environ.get("PYTEST_XDIST_WORKER"):
                Path(worker).touch()
                wait_for(lambda: Path("gw0").exists() and Path("gw1").exists(),
                         "socket policy was not exercised on both workers")
    """
    files = {
        "pytest.ini": f"[pytest]\naddopts = {addopts}\n",
        "test_a.py": source,
        "test_b.py": source,
    }
    result = run(tmp_path, runner, files, *options)
    result.check(
        0,
        [
            f"test_{file}.py::test_{name}"
            for file in ("a", "b")
            for name in ("enabled", "fixture", "blocked")
        ],
    )
    assert "falling back" not in result.output
    if runner in BURST:
        result.check_workers()


@requires_socket
@pytest.mark.parametrize("runner", [SERIAL, *BURST])
@pytest.mark.parametrize("override", [False, True])
def test_allow_hosts_and_blocked_failure(tmp_path, runner, override):
    allowed = "127.0.0.3,127.0.0.1"
    configured = "127.0.0.2" if override else allowed
    files = {
        "pytest.ini": f"[pytest]\naddopts = --disable-socket --allow-hosts={configured}\n",
        "test_hosts.py": """
            import socket
            from probe import record

            def test_selected(request):
                record(request)
                # UDP connect sets a destination without sending any packets.
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                    sock.connect(("127.0.0.1", 12345))
                    sock.connect(("127.0.0.2", 12345))

            def test_unselected(request):
                record(request)
        """,
    }
    options = ("-p", "socket") if runner == "serial" else ()
    if override:
        options += ("--allow-hosts", allowed)
    result = run(tmp_path, runner, files, *options, "test_hosts.py::test_selected")
    result.check(1, ["test_hosts.py::test_selected"])
    assert "SocketConnectBlockedError" in result.output
    assert 'with host "127.0.0.2"' in result.output
    assert "falling back" not in result.output
    if runner in BURST:
        assert result.events[0].burst == "1"


@requires_socket
def test_force_enable_overrides_config(tmp_path):
    files = {
        "pytest.ini": "[pytest]\naddopts = --disable-socket\n",
        "test_enabled.py": """
            import socket
            from probe import record

            def test_override(request):
                record(request)
                socket.socket().close()
        """,
    }
    result = run(tmp_path, "plugin", files, "--force-enable-socket")
    result.check(0, ["test_enabled.py::test_override"])
    assert result.events[0].burst == "1"


@requires_socket
@pytest.mark.parametrize(
    ("files", "options", "reason"),
    [
        (
            {"pytest_socket.py": "raise AssertionError('imported the local shadow')"},
            (),
            "local module shadows worker plugin socket",
        ),
        (
            {
                "extra-1.dist-info/METADATA": "Name: extra\nVersion: 1\n",
                "extra-1.dist-info/entry_points.txt": "[pytest11]\nsocket = extra\n",
                "extra.py": "raise AssertionError('imported the competing entry point')",
            },
            (),
            "local entry point shadows worker plugin socket",
        ),
        (
            {"unit/conftest.py": "pytest_plugins = ['socket']"},
            ("--disable-plugin-autoload", "-p", "burst"),
            "pytest-socket needs -p socket",
        ),
        (
            {},
            ("--disable-plugin-autoload", "-p", "burst", "-p", "pytest_socket"),
            "unknown pytest plugin pytest_socket",
        ),
    ],
)
def test_unsupported_loading_stays_serial_and_blocked(tmp_path, files, options, reason):
    files["unit/test_offline.py"] = """
        import socket
        import pytest
        from pytest_socket import SocketBlockedError
        from probe import record

        def test_once(request):
            record(request)
            with pytest.raises(SocketBlockedError):
                socket.socket()
    """
    result = run(
        tmp_path, "plugin", files, *options, "--disable-socket", "unit", trace=True
    )
    assert "burst: gw" not in result.output
    # Before 9.2, pytest_plugins resolves 'socket' as the stdlib module.
    # Preserve pytest's usage error when the option was never registered.
    if "unit/conftest.py" in files and pytest.version_tuple < (9, 2):
        result.check(4, [])
        assert "unrecognized arguments: --disable-socket" in result.output
        return
    result.check(0, ["unit/test_offline.py::test_once"])
    assert f"falling back to regular pytest: {reason}" in result.output
    assert result.events[0].worker is None


@pytest.mark.parametrize("version", ["0.6.0", "0.8.2", "0.9.0rc1"])
def test_unreviewed_socket_version_with_identical_hooks(tmp_path, version):
    # A local entry point for the native launcher's python -m pytest process.
    # Keep this boundary check runnable without installing pytest-socket.
    info = f"pytest_socket-{version}.dist-info"
    files = {
        f"{info}/METADATA": f"Name: pytest-socket\nVersion: {version}\n",
        f"{info}/entry_points.txt": "[pytest11]\nsocket = pytest_socket\n",
        "pytest_socket/__init__.py": """
            def pytest_addoption(parser): pass
            def pytest_configure(config): pass
            def pytest_runtest_setup(item): pass
            def pytest_runtest_teardown(): pass
        """,
        "test_ok.py": "from probe import record\ndef test_ok(request): record(request)",
    }
    result = run(tmp_path, "native", files, trace=True)
    result.check(0, ["test_ok.py::test_ok"])
    assert f"unsupported pytest-socket version {version}" in result.output
    assert "burst: gw" not in result.output
    assert result.events[0].worker is None
