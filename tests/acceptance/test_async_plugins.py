"""Exercise the installed async runners in synthetic pytest projects."""

from importlib.metadata import entry_points, version
from xml.etree import ElementTree

import pytest

from .project import BURST, SERIAL, XDIST, run

pytestmark = pytest.mark.skipif(
    not entry_points(group="pytest11", name="asyncio")
    or not entry_points(group="pytest11", name="anyio")
    or version("pytest-asyncio") != "1.5.0"
    or version("anyio") != "4.16.0",
    reason="requires pytest-asyncio 1.5.0 and AnyIO 4.16.0",
)

INI = "[pytest]\nasyncio_mode = auto\nasyncio_default_fixture_loop_scope = function\n"
EXPLICIT = ("-p", "asyncio", "-p", "anyio")

FIXTURES = """
    import asyncio
    from contextvars import ContextVar
    import pytest
    from probe import record

    owner = ContextVar("owner", default=None)

    @pytest.fixture
    def loops(request):
        seen = []
        assert owner.get() is None
        yield seen
        assert len(seen) == 1 and seen[0].is_closed()
        assert owner.get() is None
        record(request, "closed")

    @pytest.fixture
    async def resource(request, loops):
        loop = asyncio.get_running_loop()
        loops.append(loop)
        owner.set(request.node.nodeid)
        record(request, "setup")
        yield loop, owner
        await asyncio.sleep(0)
        assert loop is asyncio.get_running_loop()
        assert owner.get() == request.node.nodeid
        record(request, "teardown")
"""


@pytest.mark.parametrize("runner", [SERIAL, XDIST, *BURST])
@pytest.mark.parametrize("mode", ["asyncio", "anyio", "anyio-auto"])
def test_async_fixtures_selection_and_failure(tmp_path, runner, mode):
    options = () if runner in BURST else EXPLICIT
    ini, mark, backend = INI, "", ""
    if mode == "anyio":
        # Both plugins strict, with AnyIO owning explicitly marked coroutines.
        mark, backend = "@pytest.mark.anyio", "asyncio-"
        options += ("--asyncio-mode=strict", "--anyio-mode=strict")
        if runner != "serial":
            options += ("--dist=loadfile",)
    elif mode == "anyio-auto":
        ini, backend = "[pytest]\n", "asyncio-"
        options = ("-p", "no:asyncio", "-p", "anyio", "--anyio-mode=auto")
    source = f"""
        import asyncio
        import os
        from pathlib import Path
        import pytest
        from probe import record, wait_for

        {mark}
        @pytest.mark.parametrize("i", [0, 1])
        async def test_case(request, resource, i):
            loop, owner = resource
            assert request.config.pluginmanager.hasplugin("anyio")
            assert request.config.pluginmanager.hasplugin("asyncio") == {mode != "anyio-auto"}
            assert ("anyio_backend" in request.fixturenames) == {bool(backend)}
            assert loop is asyncio.get_running_loop()
            assert owner.get() == request.node.nodeid
            await asyncio.sleep(0)
            record(request)
            if worker := os.environ.get("PYTEST_XDIST_WORKER"):
                Path(worker).touch()
                await asyncio.to_thread(wait_for,
                    lambda: Path("gw0").exists() and Path("gw1").exists(),
                    "both workers must enter a coroutine")
            if i and Path(__file__).stem == "test_b":
                pytest.fail("deliberate async failure")

        @pytest.mark.serial
        async def test_excluded(request):
            record(request)
    """
    files = {
        "pytest.ini": ini + "markers = serial\n",
        "conftest.py": FIXTURES,
        "test_a.py": source,
        "test_b.py": source,
    }
    result = run(
        tmp_path, runner, files, *options, "-m", "not serial", "--junitxml=report.xml"
    )
    expected = [
        f"test_{name}.py::test_case[{backend}{i}]" for name in "ab" for i in range(2)
    ]
    result.check(1, expected)
    assert "falling back" not in result.output
    assert "1 failed, 3 passed" in result.output
    assert "deliberate async failure" in result.output
    failures = ElementTree.parse(tmp_path / "report.xml").findall(
        ".//testcase[failure]"
    )
    assert [(f.get("classname"), f.get("name")) for f in failures] == [
        ("test_b", f"test_case[{backend}1]")
    ]
    for nodeid in expected:
        events = [e for e in result.events if e.nodeid == nodeid]
        assert [e.phase for e in events] == ["setup", "call", "teardown", "closed"]
        assert len({e.pid for e in events}) == 1
    if runner != "serial":
        result.check_workers()


@pytest.mark.parametrize("runner", BURST)
@pytest.mark.parametrize("paired", [False, True])
def test_explicit_plugins_and_asyncio_options(tmp_path, runner, paired):
    source = f"""
        import asyncio
        from probe import record

        async def test_debug(request):
            assert request.config.pluginmanager.hasplugin("anyio") == {paired}
            assert asyncio.get_running_loop().get_debug()
            record(request)
    """
    files = {
        "pytest.ini": "[pytest]\naddopts = --asyncio-debug --asyncio-mode=auto\n",
        "test_debug.py": source,
    }
    result = run(
        tmp_path,
        runner,
        files,
        "--disable-plugin-autoload",
        "-p",
        "burst",
        *(EXPLICIT if paired else ("-p", "asyncio")),
        "-o",
        "asyncio_default_fixture_loop_scope=function",
    )
    result.check(0, ["test_debug.py::test_debug"])
    assert result.events[0].burst == "1"


@pytest.mark.parametrize(
    ("options", "reason"),
    [
        (
            ("-o", "asyncio_default_test_loop_scope=module"),
            "asyncio_default_test_loop_scope=function",
        ),
        (
            ("-o", "asyncio_default_fixture_loop_scope=session"),
            "asyncio_default_fixture_loop_scope=function",
        ),
        (("--anyio-mode=auto",), "AnyIO auto mode with pytest-asyncio"),
        (
            ("-o", "anyio_mode=auto", "--anyio-mode=strict"),
            "AnyIO auto mode with pytest-asyncio",
        ),
        (("--doctest-modules",), "--doctest-modules with async plugins"),
    ],
)
def test_unsupported_configuration_stays_serial(tmp_path, options, reason):
    _fallback(tmp_path, {}, reason, *options)


@pytest.mark.parametrize(
    ("files", "reason"),
    [
        (
            {"pytest.ini": "[pytest]\nasyncio_mode = auto\n"},
            "asyncio_default_fixture_loop_scope=function",
        ),
        (
            {"pytest_asyncio.py": "raise AssertionError"},
            "local module shadows worker plugin asyncio",
        ),
        (
            {"anyio.py": "raise AssertionError"},
            "local module shadows worker plugin anyio",
        ),
        (
            {"trio.py": "raise AssertionError"},
            "local module shadows worker import trio",
        ),
        (
            {
                "extra-1.dist-info/METADATA": "Name: extra\nVersion: 1\n",
                "extra-1.dist-info/entry_points.txt": "[pytest11]\nasyncio = extra\n",
                "extra.py": "raise AssertionError",
            },
            "local entry point shadows worker plugin asyncio",
        ),
        (
            {
                "conftest.py": "def pytest_asyncio_loop_factories(config, item): return None"
            },
            "implements pytest_asyncio_loop_factories",
        ),
        (
            {
                "conftest.py": "import anyio.pytest_plugin as p\np.pytest_fixture_setup = None"
            },
            "unsupported anyio hook pytest_fixture_setup",
        ),
        (
            {
                "conftest.py": """
                    import anyio.pytest_plugin as p
                    import pytest
                    p.anyio_backend = pytest.fixture(params=["asyncio", "trio"])(lambda request: request.param)
                """
            },
            "AnyIO requires only the asyncio backend",
        ),
    ],
)
def test_unsafe_worker_startup_stays_serial(tmp_path, files, reason):
    _fallback(tmp_path, files, reason)


def test_conftest_only_loading_stays_serial(tmp_path):
    _fallback(
        tmp_path,
        {"pytest.ini": "[pytest]\n", "conftest.py": "pytest_plugins = ['anyio']"},
        "anyio needs -p anyio"
        if pytest.version_tuple >= (9, 2)
        else "unsupported pytest plugin anyio (anyio)",
        "--disable-plugin-autoload",
        "-p",
        "burst",
    )


@pytest.mark.parametrize(
    ("name", "project", "module", "release", "reason"),
    [
        (
            "asyncio",
            "pytest-asyncio",
            "pytest_asyncio.plugin",
            "1.5.1",
            "unsupported pytest-asyncio version 1.5.1",
        ),
        (
            "anyio",
            "anyio",
            "anyio.pytest_plugin",
            "4.15.1",
            "unsupported anyio version 4.15.1",
        ),
        (
            "anyio",
            "other",
            "anyio.pytest_plugin",
            "4.16.0",
            "unsupported pytest plugin anyio",
        ),
        (
            "datasette",
            "datasette",
            "datasette._pytest_plugin",
            "1.0a49",
            "unknown pytest plugin datasette",
        ),
    ],
)
def test_unverified_entry_points_stay_serial(
    tmp_path, name, project, module, release, reason
):
    # python -m pytest finds the synthetic distribution first. Even the
    # audited async pair cannot authorize a separate protocol wrapper.
    info = f"{project.replace('-', '_')}-{release}.dist-info"
    files = {
        "pytest.ini": INI if name == "datasette" else "[pytest]\n",
        f"{info}/METADATA": f"Name: {project}\nVersion: {release}\n",
        f"{info}/entry_points.txt": f"[pytest11]\n{name} = {module}\n",
        f"{module.partition('.')[0]}/__init__.py": "",
        f"{module.replace('.', '/')}.py": """
            import pytest
            @pytest.hookimpl(hookwrapper=True)
            def pytest_runtest_protocol(item, nextitem):
                yield
        """,
    }
    _fallback(tmp_path, files, reason, runner="native")


def _fallback(tmp_path, files, reason, *options, runner="plugin"):
    project = {
        "pytest.ini": INI,
        "test_once.py": """
            from probe import record
            def test_once(request): record(request)
        """,
        **files,
    }
    result = run(tmp_path, runner, project, *options, trace=True)
    result.check(0, ["test_once.py::test_once"])
    assert "falling back to regular pytest" in result.output and reason in result.output
    assert result.events[0].worker is None and "burst: gw" not in result.output


@pytest.mark.parametrize(
    "change",
    [
        'config.pluginmanager.unregister(name="anyio")',
        "config.option.asyncio_debug = True",
    ],
)
def test_worker_drift_aborts_before_collection(tmp_path, change):
    files = {
        "pytest.ini": INI,
        "conftest.py": f"""
            import os
            import pytest
            if os.environ.get("PYTEST_BURST_WORKER"):
                @pytest.hookimpl(tryfirst=True)
                def pytest_configure(config):
                    {change}
        """,
        "test_never.py": "from pathlib import Path\nPath('collected').touch()",
    }
    result = run(tmp_path, "native", files)
    assert result.status == pytest.ExitCode.INTERNAL_ERROR, result.output
    assert "async plugins or settings differ from controller" in result.output
    assert not (tmp_path / "collected").exists()
