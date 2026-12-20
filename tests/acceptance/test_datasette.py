"""Exercise serial fallback with a synthetic Datasette 1.0a49-style plugin."""

from importlib.metadata import entry_points, version
from xml.etree import ElementTree

import pytest

from .project import BURST, SERIAL, run

# pythonpath makes this local pytest11 entry point visible to the console
# script as well as python -m pytest. No installed Datasette is required.
PROJECT = {
    "pytest.ini": "[pytest]\npythonpath = .\nmarkers =\n    serial\n    playwright\n",
    "datasette-1.0a49.dist-info/METADATA": "Name: datasette\nVersion: 1.0a49\n",
    "datasette-1.0a49.dist-info/entry_points.txt": (
        "[pytest11]\ndatasette = datasette._pytest_plugin\n"
    ),
    "datasette/__init__.py": "",
    "datasette/app.py": """
        from probe import record

        class Resource:
            def __init__(self, request, name):
                self.request, self.name = request, name
                self.closed = False

            def close(self):
                from ._pytest_plugin import active
                if self.request.scope == "function":
                    assert active.get() is None
                record(self.request, "close " + self.name)
                assert not self.closed
                self.closed = True
                if self.name == "broken":
                    raise OSError("close failed")
    """,
    "datasette/_pytest_plugin.py": """
        from contextvars import ContextVar
        from weakref import ref
        import pytest

        active = ContextVar("active", default=None)

        def pytest_addoption(parser):
            parser.addini("datasette_autoclose", "track resources", default="true")

        def pytest_configure(config):
            if config.getini("datasette_autoclose") == "true":
                from .app import Resource
                original = Resource.__init__

                def track(self, *args):
                    original(self, *args)
                    if active.get() is not None:
                        active.get().append(ref(self))

                Resource.__init__ = track

        @pytest.hookimpl(hookwrapper=True)
        def pytest_runtest_protocol(item, nextitem):
            if item.config.getini("datasette_autoclose") != "true":
                yield
                return
            refs = []
            token = active.set(refs)
            try:
                yield
            finally:
                active.reset(token)
                for handle in reversed(refs):
                    resource = handle()
                    if resource is not None:
                        try:
                            resource.close()
                        except Exception as exc:
                            item.warn(pytest.PytestUnraisableExceptionWarning(str(exc)))

        @pytest.hookimpl(hookwrapper=True)
        def pytest_fixture_setup(fixturedef, request):
            refs = active.get()
            before = len(refs) if refs is not None else 0
            yield
            if refs is not None and fixturedef.scope != "function":
                del refs[before:]
    """,
}

WRAPPERS = "wraps pytest_runtest_protocol and pytest_fixture_setup"


def _run(tmp_path, runner, files, *options):
    args = ("-p", "datasette") if runner == "serial" else ()
    result = run(
        tmp_path,
        runner,
        {**PROJECT, **files},
        *args,
        *options,
        "-m",
        "not serial",
        trace=True,
    )
    if runner in BURST:
        assert (
            "falling back to regular pytest: unknown pytest plugin datasette "
            f"(datasette._pytest_plugin) {WRAPPERS}" in result.output
        ), result.output
        assert "Use -n 0" in result.output
    assert "burst: gw" not in result.output
    assert all(e.worker is None and e.burst is None for e in result.events)
    assert len({e.pid for e in result.events}) == 1
    return result


@pytest.mark.parametrize("runner", [SERIAL, *BURST])
def test_protocol_cleanup_after_errors_and_wider_fixture_reuse(tmp_path, runner):
    files = {
        "test_resources.py": """
            import gc
            import pytest
            from datasette.app import Resource
            from probe import record

            # Keep only the resources we expect to survive to protocol exit.
            live = []

            @pytest.fixture(scope="module")
            def shared(request):
                resource = Resource(request, "module")
                yield resource
                resource.close()

            @pytest.fixture
            def local(request):
                live.append(Resource(request, "setup"))
                yield
                live.append(Resource(request, "teardown"))
                pytest.fail("teardown failed")

            def test_call(request, shared, local):
                record(request)
                live.append(Resource(request, "call"))
                Resource(request, "unreferenced")
                gc.collect()
                pytest.fail("call failed")

            @pytest.fixture
            def incomplete(request):
                live.append(Resource(request, "incomplete"))
                pytest.fail("setup failed")

            def test_setup(request, incomplete):
                record(request)

            def test_reuse(request, shared):
                record(request)
                assert not shared.closed
                assert all(resource.closed for resource in live)

            @pytest.mark.serial
            def test_excluded(request):
                record(request)
        """
    }
    result = _run(tmp_path, runner, files, "--junitxml=report.xml")
    result.check(1, ["test_resources.py::test_call", "test_resources.py::test_reuse"])
    assert [e.phase for e in result.events] == [
        "call",
        "close teardown",
        "close call",
        "close setup",
        "close incomplete",
        "call",
        "close module",
    ]
    assert "1 deselected" in result.output
    assert "PytestUnraisableExceptionWarning" not in result.output
    root = ElementTree.parse(tmp_path / "report.xml")
    assert len(root.findall(".//failure")) == 1
    assert len(root.findall(".//error")) == 2
    for kind, name, message in (
        ("failure", "test_call", "call failed"),
        ("error", "test_call", "teardown failed"),
        ("error", "test_setup", "setup failed"),
    ):
        assert any(
            message in node.get("message", "")
            for node in root.findall(f".//testcase[@name='{name}']/{kind}")
        ), result.output


@pytest.mark.parametrize("runner", [SERIAL, *BURST])
@pytest.mark.parametrize("mode", ["default", "disabled", "error"])
def test_close_warning_and_autoclose_setting(tmp_path, runner, mode):
    files = {
        "test_close.py": """
            from datasette.app import Resource
            from probe import record
            live = []

            def test_close(request):
                record(request)
                live.extend([Resource(request, "first"), Resource(request, "broken")])
        """
    }
    args = {
        "default": (),
        "disabled": ("-o", "datasette_autoclose=false"),
        "error": ("-W", "error::pytest.PytestUnraisableExceptionWarning"),
    }[mode]
    result = _run(tmp_path, runner, files, *args)
    warning = "PytestUnraisableExceptionWarning: close failed"
    if mode == "error":
        # The warning is raised after pytest has reported teardown.
        result.check(pytest.ExitCode.INTERNAL_ERROR, ["test_close.py::test_close"])
        assert warning in result.output
        assert [e.phase for e in result.events] == ["call", "close broken"]
    else:
        result.check(0, ["test_close.py::test_close"])
        assert result.output.count(warning) == int(mode == "default")
        expected = ["close broken", "close first"] if mode == "default" else []
        assert [e.phase for e in result.events] == ["call", *expected]


@pytest.mark.skipif(
    not entry_points(group="pytest11", name="asyncio")
    or not entry_points(group="pytest11", name="anyio")
    or version("pytest-asyncio") != "1.5.0"
    or version("anyio") != "4.16.0",
    reason="requires pytest-asyncio 1.5.0 and AnyIO 4.16.0",
)
@pytest.mark.parametrize("runner", [SERIAL, *BURST])
@pytest.mark.parametrize("playwright", [False, True])
def test_project_hooks_and_session_loop(tmp_path, runner, playwright):
    files = {
        "pytest.ini": PROJECT["pytest.ini"]
        + ("asyncio_mode = auto\nasyncio_default_fixture_loop_scope = function\n"),
        "conftest.py": """
            import asyncio
            import sys
            from pathlib import Path
            import pytest
            import pytest_asyncio
            from datasette.app import Resource

            def pytest_addoption(parser):
                parser.addoption("--playwright", action="store_true")

            def pytest_configure(config):
                sys._called_from_test = True

            def pytest_unconfigure(config):
                del sys._called_from_test
                Path("unconfigured").touch()

            def pytest_collection_modifyitems(config, items):
                if not config.getoption("--playwright"):
                    for item in items:
                        if "playwright" in item.keywords:
                            item.add_marker(pytest.mark.skip(reason="needs --playwright"))
                items.sort(key=lambda item: item.name != "test_first")

            @pytest_asyncio.fixture(scope="session", loop_scope="session")
            async def client(request):
                loop = asyncio.get_running_loop()
                resource = Resource(request, "session")
                yield resource
                assert loop is asyncio.get_running_loop()
                resource.close()
        """,
        "test_a.py": """
            import pytest
            from probe import record

            async def test_reuse(request, client):
                record(request)
                assert not client.closed and client.ready

            @pytest.mark.playwright
            async def test_browser(request, client):
                record(request)
                assert not client.closed
        """,
        "test_b.py": """
            import sys
            from probe import record

            async def test_first(request, client):
                record(request)
                assert sys._called_from_test
                client.ready = True
        """,
    }
    options = ("-p", "asyncio", "-p", "anyio") if runner == "serial" else ()
    if playwright:
        options += ("--playwright",)
    result = _run(tmp_path, runner, files, *options)
    calls = ["test_b.py::test_first", "test_a.py::test_reuse"]
    if playwright:
        calls.append("test_a.py::test_browser")
    else:
        assert "1 skipped" in result.output
    result.check(0, calls)
    assert [e.nodeid for e in result.events if e.phase == "call"] == calls
    assert [e.phase for e in result.events] == ["call"] * len(calls) + ["close session"]
    assert (tmp_path / "unconfigured").exists()


@pytest.mark.parametrize("paired", [True, False])
def test_diagnostic_requires_both_wrappers_on_one_plugin(tmp_path, paired):
    # The registration can use aliases. A wrapper on another plugin cannot
    # turn a plain fixture hook on the rejected plugin into a wrapper.
    protocol = """
        import pytest
        @pytest.hookimpl(wrapper=True, specname="pytest_runtest_protocol")
        def pytest_outer():
            return (yield)
    """
    fixture = """
        import pytest
        @pytest.hookimpl(hookwrapper=True, specname="pytest_fixture_setup")
        def pytest_inner():
            yield
    """
    plain = """
        def pytest_fixture_setup():
            pass
    """
    files = {
        "observer.py": protocol + (fixture if paired else plain),
        "other.py": "" if paired else fixture,
        "test_once.py": "from probe import record\ndef test_once(request): record(request)",
    }
    result = run(tmp_path, "native", files, "-p", "observer", "-p", "other")
    result.check(0, ["test_once.py::test_once"])
    assert "unknown pytest plugin observer (observer)" in result.output
    assert (WRAPPERS in result.output) is paired
