"""Compare the installed Hypothesis pytest11 plugin with regular pytest."""

import base64
from collections import Counter
from importlib.metadata import entry_points
from importlib.util import find_spec
from pathlib import Path
from xml.etree import ElementTree

import pytest

from .project import BURST, PROBE, SERIAL, run

pytestmark = pytest.mark.skipif(
    not entry_points(group="pytest11", name="hypothesispytest"),
    reason="requires Hypothesis 6.177.0",
)

EXPLICIT = ("-p", "hypothesispytest")


def statistics(path):
    return {
        prop.attrib["name"]: base64.b64decode(prop.attrib["value"]).decode()
        for prop in ElementTree.parse(path).findall(".//properties/property")
    }


@pytest.mark.parametrize("runner", [SERIAL, *BURST])
def test_generated_selection_and_default_reports(tmp_path, runner):
    source = """
        import pytest
        from hypothesis import given, settings, strategies as st
        from probe import record

        @pytest.mark.parametrize("case", ["keep", "drop"])
        @settings(max_examples=4, deadline=None, database=None)
        @given(st.integers())
        def test_generated(request, case, n):
            assert request.config.pluginmanager.hasplugin("hypothesispytest")
            assert request.node.get_closest_marker("hypothesis")
            assert request.config.option.hypothesis_seed is None
            assert len(request.session.items) == 2
            if not hasattr(request.node, "seen"):
                request.node.seen = True
                record(request)
            record(request, f"draw={n}")

        def test_ordinary(request):
            record(request)
            pytest.fail("must be excluded by -m")
    """
    files = {
        "pytest.ini": "[pytest]\ntestpaths = tests\n",
        "tests/test_a.py": source,
        "tests/test_b.py": source,
        "tests/.hypothesis/test_bad.py": "raise AssertionError('ignored directory')",
    }
    args = EXPLICIT if runner == "serial" else ()
    result = run(
        tmp_path,
        runner,
        files,
        *args,
        "--strict-markers",
        "-m",
        "hypothesis",
        "-k",
        "not drop",
        "--junitxml=report.xml",
    )
    expected = [f"tests/test_{module}.py::test_generated[keep]" for module in "ab"]
    result.check(0, expected)
    if runner in BURST:
        result.check_workers()
        assert "switching from --dist=worksteal to --dist=loadfile" in result.output
    assert "Hypothesis Statistics" not in result.output
    assert Counter(
        e.nodeid for e in result.events if e.phase.startswith("draw=")
    ) == Counter(expected * 4)
    stats = statistics(tmp_path / "report.xml")
    assert len(stats) == 2
    for node in expected:
        assert "4 passing" in stats["hypothesis-statistics-" + node]


@pytest.mark.parametrize("seed", ["0", "string seed"])
def test_profile_and_effective_options_match_serial_draws(tmp_path, seed):
    files = {
        "pytest.ini": """
            [pytest]
            addopts = --hypothesis-profile=small --hypothesis-verbosity=verbose
                      --hypothesis-seed=ignored --hypothesis-explain --hypothesis-show-statistics
        """,
        "conftest.py": """
            from hypothesis import Phase, settings
            settings.register_profile("small", max_examples=5, phases=(Phase.generate,),
                                      deadline=None, derandomize=False, database=None)
        """,
    }
    source = """
        from hypothesis import Phase, Verbosity, core, given, settings, strategies as st
        from probe import record

        @given(st.integers())
        def test_property(request, value):
            opt = request.config.option
            assert opt.hypothesis_profile == "small"
            assert opt.hypothesis_show_statistics and opt.hypothesis_explain
            assert settings.default.verbosity == Verbosity.verbose
            assert Phase.explain in settings.default.phases
            assert core.global_force_seed == (0 if opt.hypothesis_seed == "0" else "string seed")
            record(request, str(value))
    """
    files.update({"test_a.py": source, "test_b.py": source})
    args = (*EXPLICIT, "--hypothesis-seed", seed)
    baseline = run(tmp_path / "serial", "serial", files, *args)
    result = run(
        tmp_path / "burst",
        "plugin",
        files,
        "--disable-plugin-autoload",
        "-p",
        "burst",
        "--dist=loadfile",
        *args,
    )
    for sample in (baseline, result):
        assert sample.status == 0, sample.output
        assert sample.output.count("Hypothesis Statistics") == 1
        assert sample.output.count("5 passing") == 2
        assert (
            "hypothesis profile 'small-with-verbose-verbosity-with-explain-phase'"
            in sample.output
        )
        assert len(sample.events) == 10
    result.check_workers()
    for module in "ab":
        node = f"test_{module}.py::test_property"
        assert [e.phase for e in result.events if e.nodeid == node] == [
            e.phase for e in baseline.events if e.nodeid == node
        ]


@pytest.mark.parametrize("runner", [SERIAL, "plugin"])
def test_failure_examples_health_check_and_statistics(tmp_path, runner):
    files = {
        "conftest.py": """
            import pytest
            from probe import record

            @pytest.fixture(autouse=True)
            def observed(request):
                record(request)
        """,
        "test_bug.py": """
            from hypothesis import example, given, note, settings, strategies as st

            @settings(deadline=None, database=None)
            @given(st.integers())
            def test_bug(value):
                note("property detail")
                assert False, "property failed"
        """,
        "test_fixture.py": """
            from hypothesis import given, strategies as st

            @given(st.integers())
            def test_fixture(tmp_path, value):
                pass
        """,
    }
    args = EXPLICIT if runner == "serial" else ()
    result = run(
        tmp_path,
        runner,
        files,
        *args,
        "--hypothesis-show-statistics",
        "--junitxml=report.xml",
    )
    result.check(1, ["test_bug.py::test_bug", "test_fixture.py::test_fixture"])
    if runner in BURST:
        result.check_workers()
    assert "2 failed" in result.output
    assert "FailedHealthCheck" in result.output
    assert (
        "Hypothesis Statistics" in result.output
        and "test_bug.py::test_bug:" in result.output
    )
    xml = (tmp_path / "report.xml").read_text(encoding="utf-8")
    for text in (
        "property failed",
        "Failing test case: test_bug(",
        "value=0",
        "property detail",
    ):
        assert text in result.output and text in xml
    assert (
        "failing"
        in statistics(tmp_path / "report.xml")[
            "hypothesis-statistics-test_bug.py::test_bug"
        ]
    )
    if find_spec("libcst"):
        assert result.output.count("git apply") == 1
        (patch,) = (tmp_path / ".hypothesis" / "patches").glob("*.patch")
        contents = patch.read_text(encoding="utf-8")
        assert "@example(" in contents and "value=0" in contents


@pytest.mark.parametrize(
    ("extra", "reason"),
    [
        (
            {"_hypothesis_pytestplugin.py": "raise AssertionError('worker shadow')"},
            "expected installed Hypothesis module _hypothesis_pytestplugin",
        ),
        (
            {"_hypothesis_globals.py": "raise AssertionError('worker shadow')"},
            "expected installed Hypothesis module _hypothesis_globals",
        ),
        (
            {
                "other-1.dist-info/METADATA": "Name: other\nVersion: 1\n",
                "other-1.dist-info/entry_points.txt": "[pytest11]\nhypothesispytest = other\n",
                "other.py": "raise AssertionError('competing plugin imported')",
            },
            "local entry point shadows worker plugin hypothesispytest",
        ),
        (
            {
                "conftest.py": """
                    def pytest_configure(config):
                        for impl in config.hook.pytest_runtest_call.get_hookimpls():
                            if impl.plugin_name == "hypothesispytest":
                                impl.tryfirst = True
                """,
            },
            "unsupported Hypothesis hook pytest_runtest_call",
        ),
        (
            {
                "conftest.py": "def pytest_configure(config): config.option.hypothesis_more = True"
            },
            "unsupported Hypothesis options",
        ),
        (
            {
                "conftest.py": """
                    from hypothesis import settings
                    settings.register_profile("observe", observability=True)
                    settings.load_profile("observe")
                """,
            },
            "Hypothesis observability requires regular pytest",
        ),
        (
            {
                "pytest.ini": "[pytest]\nnorecursedirs = build\n",
                ".hypothesis/test_invalid.py": "raise AssertionError('must be ignored')",
            },
            "Hypothesis needs .hypothesis excluded by norecursedirs",
        ),
    ],
)
def test_unsafe_plugin_stays_serial_with_options(tmp_path, extra, reason):
    files = {
        **extra,
        "test_once.py": """
            from hypothesis import core
            from probe import record

            def test_once(request):
                record(request)
                assert core.global_force_seed == 0
        """,
    }
    result = run(tmp_path, "plugin", files, "--hypothesis-seed=0", trace=True)
    result.check(0, ["test_once.py::test_once"])
    assert f"falling back to regular pytest: {reason}" in result.output
    assert result.events[0].worker is None and "burst: gw" not in result.output


@pytest.mark.parametrize(
    ("extra", "reason"),
    [
        (
            {"hypothesis.py": "raise AssertionError('shadow')"},
            "expected installed Hypothesis module hypothesis",
        ),
        (
            {
                "extra-1.dist-info/METADATA": "Name: extra\nVersion: 1\n",
                "extra-1.dist-info/entry_points.txt": "[hypothesis]\nextra = extra:register\n",
                "extra.py": "raise AssertionError('worker-only registration')",
            },
            "custom Hypothesis entry points",
        ),
    ],
)
def test_worker_only_imports_are_rejected_before_loading(tmp_path, extra, reason):
    # Only python -m adds cwd. Keep it off the console script's import path.
    files = {
        **extra,
        "test_once.py": PROBE + "\ndef test_once(request): record(request)",
    }
    result = run(
        tmp_path, "plugin", files, "--noconftest", "--import-mode=importlib", trace=True
    )
    result.check(0, ["test_once.py::test_once"])
    assert f"falling back to regular pytest: {reason}" in result.output
    assert result.events[0].worker is None and "burst: gw" not in result.output


def test_profile_from_target_only_conftest_is_available_before_configuration(tmp_path):
    files = {
        "unit/conftest.py": """
            from hypothesis import settings
            settings.register_profile("target", max_examples=3)
        """,
        "unit/test_once.py": """
            from hypothesis import settings
            from probe import record

            def test_once(request):
                record(request)
                assert settings.default.max_examples == 3
        """,
    }
    result = run(
        tmp_path, "plugin", files, "--hypothesis-profile=target", "unit", trace=True
    )
    result.check(0, ["unit/test_once.py::test_once"])
    assert "worker startup may omit Hypothesis configuration" in result.output
    assert result.events[0].worker is None and "burst: gw" not in result.output


def test_conftest_only_registration_stays_serial(tmp_path):
    # Pytest learned to resolve entry points in pytest_plugins in 9.2.
    name = (
        "hypothesispytest"
        if pytest.version_tuple >= (9, 2)
        else "_hypothesis_pytestplugin"
    )
    files = {
        "unit/conftest.py": f"pytest_plugins = [{name!r}]",
        "unit/test_once.py": "from probe import record\ndef test_once(request): record(request)",
    }
    result = run(
        tmp_path, "plugin", files, "--disable-plugin-autoload", "-p", "burst", "unit"
    )
    result.check(0, ["unit/test_once.py::test_once"])
    assert "falling back" in result.output and result.events[0].worker is None
    if name == "hypothesispytest":
        assert "hypothesis needs -p hypothesispytest" in result.output
    else:
        assert "unknown pytest plugin _hypothesis_pytestplugin" in result.output


@pytest.mark.parametrize(
    ("project", "version", "extra", "reason"),
    [
        ("hypothesis", "6.178.0", "", "unsupported hypothesis version 6.178.0"),
        ("other", "6.177.0", "", "unsupported pytest plugin hypothesispytest"),
        (
            "hypothesis",
            "6.177.0",
            "\n@pytest.hookimpl(specname='pytest_runtest_setup')\ndef pytest_alias(item): pass\n",
            "unsupported pytest plugin hypothesispytest",
        ),
    ],
)
def test_unverified_distribution_or_hooks_stay_serial(
    tmp_path, project, version, extra, reason
):
    # The native launcher's python -m pytest sees this local entry point first.
    info = f"{project}-{version}.dist-info"
    files = {
        f"{info}/METADATA": f"Name: {project}\nVersion: {version}\n",
        f"{info}/entry_points.txt": "[pytest11]\nhypothesispytest = _hypothesis_pytestplugin\n",
        "_hypothesis_pytestplugin.py": Path(
            find_spec("_hypothesis_pytestplugin").origin
        ).read_text(encoding="utf-8")
        + extra,
        "test_once.py": "from probe import record\ndef test_once(request): record(request)",
    }
    result = run(tmp_path, "native", files, trace=True)
    result.check(0, ["test_once.py::test_once"])
    assert f"falling back to regular pytest: {reason}" in result.output
    assert result.events[0].worker is None and "burst: gw" not in result.output


def test_property_specific_observation_files_reach_one_summary(tmp_path):
    files = {
        "test_observe.py": """
            from hypothesis import given, settings, strategies as st
            from probe import record

            @settings(observability=True, database=None, deadline=None)
            @given(st.just(42))
            def test_observe(request, value):
                record(request)
        """,
    }
    result = run(tmp_path, "plugin", files)
    result.check(0, ["test_observe.py::test_observe"])
    assert result.events[0].burst == "1"
    paths = list((tmp_path / ".hypothesis" / "observed").glob("*.jsonl"))
    assert paths
    for path in paths:
        assert result.output.count(f"observations written to {path}") == 1
