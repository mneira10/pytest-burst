"""Exercise preflight in fresh pytest processes before real collection."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

# Stand in for the controller only. Pytest loads the project's actual config,
# conftests and plugins, and can continue with its normal collection on fallback.
_CONTROLLER = """
import json
from pathlib import Path
import sys
from types import ModuleType

import pytest
from pytest_burst.preflight import fallback_reason

def pytest_addoption(parser):
    group = parser.getgroup("burst")
    group._addoption("-n")
    group.addoption("--dist")

@pytest.hookimpl(trylast=True)
def pytest_sessionstart(session):
    reason = fallback_reason(session.config)
    Path("decision.json").write_text(json.dumps(reason))
    if reason is None or sys.argv[1] != "run":
        pytest.exit("Preflight complete", returncode=0)

controller = ModuleType("pytest_burst.plugin")
controller.pytest_addoption = pytest_addoption
controller.pytest_sessionstart = pytest_sessionstart
sys.exit(pytest.main(sys.argv[2:], plugins=[controller]))
"""


def decide(
    project: Path, *args: str, run_fallback: bool = False, plugins: str = ""
) -> str | None:
    decision = project / "decision.json"
    decision.unlink(missing_ok=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    if plugins:
        env["PYTEST_PLUGINS"] = plugins
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[2] / "python")
    result = subprocess.run(
        [sys.executable, "-c", _CONTROLLER, "run" if run_fallback else "stop", *args],
        env=env,
        cwd=project,
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads(decision.read_text())


def write(path: Path, source: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(source))


def test_two_files_with_fixtures_and_parameters(tmp_path):
    write(tmp_path / "pytest.ini", "[pytest]\ntestpaths = tests\n")
    write(
        tmp_path / "tests/conftest.py",
        """
        from pathlib import Path
        import pytest
        with Path("imports").open("a") as log:
            log.write("loaded")

        @pytest.fixture(scope="session")
        def offset():
            return 2

        def pytest_generate_tests(metafunc):
            if "number" in metafunc.fixturenames:
                metafunc.parametrize("number", [3, 4])
        """,
    )
    for name in ("test_a.py", "b_test.py"):
        write(
            tmp_path / "tests" / name,
            """
            from pathlib import Path
            import pytest
            Path("collected").touch()

            @pytest.mark.parametrize("value", [1, 2])
            def test_sum(value, number, offset):
                assert number + offset > value
            """,
        )
    write(tmp_path / "other/conftest.py", "raise AssertionError('unselected')")
    assert decide(tmp_path, "-n", "auto", "--dist=worksteal") is None
    assert (tmp_path / "imports").read_text() == "loaded"
    assert not (tmp_path / "collected").exists()


@pytest.mark.parametrize("location", ["conftest.py", "suite/deep/conftest.py"])
def test_cross_file_deselection_runs_once_under_regular_pytest(tmp_path, location):
    write(
        tmp_path / location,
        """
        from pathlib import Path
        with Path("imports").open("a") as log:
            log.write("loaded")

        def pytest_collection_modifyitems(config, items):
            if any(item.name == "test_keep" for item in items):
                excluded = [item for item in items if item.name == "test_exclude"]
                config.hook.pytest_deselected(items=excluded)
                items[:] = [item for item in items if item not in excluded]
        """,
    )
    write(tmp_path / "test_a.py", "def test_exclude(): assert False")
    write(
        tmp_path / "suite/deep/test_b.py",
        """
        from pathlib import Path
        def test_keep():
            assert Path("decision.json").exists()
            with Path("ran").open("a") as log:
                log.write("once")
        """,
    )
    reason = decide(tmp_path, "-n", "auto", "--dist=worksteal", run_fallback=True)
    assert "conftest.py" in reason
    if location == "conftest.py":
        assert "pytest_collection_modifyitems" in reason
    assert (tmp_path / "imports").read_text() == "loaded"
    assert (tmp_path / "ran").read_text() == "once"


def test_unloaded_conftest_is_never_executed_by_preflight(tmp_path):
    write(
        tmp_path / "pkg/deep/conftest.py",
        """
        from pathlib import Path
        Path("loaded").touch()
        pytest_plugins = ["missing"]
        """,
    )
    assert "conftest.py" in decide(tmp_path)
    assert decide(tmp_path, "--noconftest") is None
    assert not (tmp_path / "loaded").exists()


def test_pyargs_preflight_never_imports_a_target_or_parent(tmp_path):
    source = "from pathlib import Path\nPath('imported').touch()"
    write(tmp_path / "pytest.ini", "[pytest]\npythonpath = .\n")
    write(tmp_path / "sample_suite/__init__.py", source)
    write(tmp_path / "sample_suite/test_child.py", source)
    write(tmp_path / "standalone.py", source)
    assert decide(tmp_path, "--pyargs", "sample_suite", "standalone") is None
    assert "--pyargs" in decide(tmp_path, "--pyargs", "sample_suite.test_child")
    assert not (tmp_path / "imported").exists()


def test_collect_only_uses_pytest_without_running_items(tmp_path):
    write(
        tmp_path / "test_one.py",
        """
        from pathlib import Path
        Path("collected").touch()
        def test_one():
            raise AssertionError("must not run")
        """,
    )
    assert "--collect-only" in decide(tmp_path, "--co", run_fallback=True)
    assert (tmp_path / "collected").exists()


def test_basetemp_outside_project_still_checks_other_targets_and_factory(tmp_path):
    project = tmp_path / "suite"
    write(project / "pytest.ini", "[pytest]\n")
    write(project / "test_one.py", "def test_one(): pass")
    write(tmp_path / "other/test_two.py", "def test_two(): pass")
    option = "--basetemp=../other"
    assert "--basetemp" in decide(project, option, "../other/test_two.py::test_two")
    assert "--basetemp" in decide(project, option, "-p", "no:tmpdir")
    assert (tmp_path / "other/test_two.py").is_file()


def test_symlinked_basetemp_is_ambiguous(tmp_path):
    project = tmp_path / "suite"
    write(project / "test_one.py", "def test_one(): pass")
    try:
        (tmp_path / "alias").symlink_to(project, target_is_directory=True)
    except OSError as error:
        pytest.skip(f"cannot create symlink: {error}")
    assert "--basetemp" in decide(project, "--basetemp=../alias/output")
    assert not (project / "output").exists()


def test_nodeid_does_not_scan_sibling_directories(tmp_path):
    write(
        tmp_path / "suite/a/conftest.py",
        "import pytest\n@pytest.fixture\ndef n(): return 1",
    )
    write(tmp_path / "suite/a/test_one.py", "raise AssertionError('early import')")
    write(tmp_path / "suite/b/conftest.py", "raise AssertionError('unselected')")
    assert (
        decide(
            tmp_path, "suite/a/test_one.py::test_sum[a::b]", "-k", "sum", "-m", "fast"
        )
        is None
    )


def test_ignored_directories_and_blocked_plugins(tmp_path):
    for name in (".venv", "build", "dist", "__pycache__", "example.egg"):
        write(tmp_path / name / "conftest.py", "raise AssertionError('ignored')")
    write(tmp_path / "env/pyvenv.cfg", "")
    write(tmp_path / "env/lib/conftest.py", "raise AssertionError('ignored')")
    write(tmp_path / "test_doc.txt", ">>> 1\n1")
    assert "doctest" in decide(tmp_path)
    # Native discovery rejects potential doctests even if the plugin is off.
    blocked = ("-p", "no:doctest", "-p", "no:cacheprovider")
    assert "doctest" in decide(tmp_path, *blocked)
    assert decide(tmp_path, *blocked, "--ignore=test_doc.txt") is None


def test_doctest_candidates_follow_platform_case_rules(tmp_path):
    write(tmp_path / "test_notes.TXT", "")
    write(tmp_path / "notes.txt", "")
    reason = decide(tmp_path)
    if os.name == "nt":
        assert "doctest" in reason
    else:
        assert reason is None

    write(tmp_path / "test.txt", "")
    assert "test.txt" in decide(tmp_path, "--ignore=test_notes.TXT")


@pytest.mark.skipif(
    os.name == "nt" or sys.getfilesystemencoding() != "utf-8",
    reason="requires UTF-8 decoding of byte filenames",
)
def test_invalid_utf8_in_unrelated_file_still_requires_fallback(tmp_path):
    try:
        (tmp_path / os.fsdecode(b"data_\xff.json")).touch()
    except OSError as error:
        pytest.skip(f"cannot create a non-UTF-8 filename: {error}")
    assert "cannot inspect collection paths" in decide(tmp_path)


def test_virtual_environment_markers_are_checked_per_directory(tmp_path):
    for parent, marker in (("one", "pyvenv.cfg"), ("two", "conda-meta/history")):
        directory = tmp_path / parent / "pkg"
        write(directory / marker, "")
        write(directory / "conftest.py", "raise AssertionError('ignored')")
    assert decide(tmp_path) is None

    # Neither a directory named pyvenv.cfg nor a plain conda-meta file counts.
    ordinary = tmp_path / "three/pkg"
    (ordinary / "pyvenv.cfg").mkdir(parents=True)
    write(ordinary / "conda-meta", "")
    write(ordinary / "conftest.py", "raise AssertionError('early import')")
    assert str(ordinary / "conftest.py") in decide(tmp_path)


@pytest.mark.parametrize(
    "args",
    [
        ("--ignore=one/./pkg",),
        ("--ignore-glob=o?e/pkg",),
        ("-o", "norecursedirs=one/pkg"),
    ],
)
def test_directory_exclusions_can_depend_on_the_parent(tmp_path, args):
    write(tmp_path / "one/pkg/conftest.py", "raise AssertionError('ignored')")
    assert decide(tmp_path, *args) is None
    other = tmp_path / "two/pkg/conftest.py"
    write(other, "raise AssertionError('early import')")
    assert str(other) in decide(tmp_path, *args)


def test_addopts_ignores_match_absolute_paths_across_directories(tmp_path):
    write(
        tmp_path / "pytest.ini",
        "[pytest]\naddopts = --ignore=one/unused/../pkg --ignore-glob=two*pkg\n",
    )
    for parent in ("one", "two/deep"):
        write(tmp_path / parent / "pkg/conftest.py", "raise AssertionError('ignored')")
    assert decide(tmp_path) is None

    active = tmp_path / "three/pkg/conftest.py"
    write(active, "raise AssertionError('early import')")
    assert str(active) in decide(tmp_path, "--ignore-glob=*/conftest.py")


def test_nested_duplicate_imports_respect_file_ignores(tmp_path):
    for parent in ("one", "two"):
        write(tmp_path / parent / "pkg/test_same.py", "raise AssertionError")
    assert "import collision" in decide(tmp_path)
    assert decide(tmp_path, "--ignore=one/pkg/test_same.py") is None
    assert decide(tmp_path, "--import-mode=importlib") is None


def test_repeated_helpers_can_be_selected_by_custom_patterns(tmp_path):
    for parent in ("one", "two"):
        write(tmp_path / parent / "__init__.py", "")
        write(tmp_path / parent / "models.py", "raise AssertionError")
    assert decide(tmp_path) is None
    assert "import collision for models.py" in decide(
        tmp_path, "-o", "python_files=model?.py"
    )
    assert decide(tmp_path, "-o", "python_files=one/models.py") is None
    args = ("-o", "python_files=*/models.py")
    assert "import collision for models.py" in decide(tmp_path, *args)
    assert decide(tmp_path, *args, "--ignore-glob=one/*.py") is None


def test_recursive_symlinks_fail_closed(tmp_path):
    try:
        (tmp_path / "loop").symlink_to(tmp_path, target_is_directory=True)
    except OSError as error:
        pytest.skip(f"cannot create a directory symlink: {error}")
    assert "symlink" in decide(tmp_path)
    assert "symlink" in decide(tmp_path, "--ignore=other/loop")
    assert decide(tmp_path, "--ignore-glob=lo?p") is None
    assert decide(tmp_path, "-o", "norecursedirs=lo?p") is None


@pytest.mark.skipif(os.name == "nt", reason="requires POSIX permissions")
def test_unreadable_directory_only_fails_if_selected(tmp_path):
    directory = tmp_path / "pkg/closed"
    directory.mkdir(parents=True)
    directory.chmod(0)
    try:
        if os.access(directory, os.R_OK):
            pytest.skip("can still read mode 000 directories")
        assert "cannot inspect collection paths" in decide(tmp_path)
        assert decide(tmp_path, "-o", "norecursedirs=closed") is None
    finally:
        directory.chmod(0o700)


def test_overlapping_arguments(tmp_path):
    write(tmp_path / "suite/test_a.py", "def test_a(): pass")
    assert "overlapping" in decide(tmp_path, "suite", "suite/test_a.py::test_a")
    assert "ambiguous" in decide(tmp_path, "suite/test_a.py", "suite/test_a.py")


def test_grouped_selectors_stay_opaque_and_do_not_import_files(tmp_path):
    write(tmp_path / "test_a.py", "raise AssertionError('early import')")
    assert (
        decide(
            tmp_path,
            "test_a.py::TestA::test_it[a::b [1]]",
            "./test_a.py::test_it",
            "test_a.py::TestA::test_it[a::b [2]]",
        )
        is None
    )


@pytest.mark.parametrize("last", ["::test_a[2]", "::test_a", "::", ""])
def test_repeated_filename_still_checks_aliases_and_overlap(tmp_path, last):
    write(tmp_path / "test_a.py", "raise AssertionError('early import')")
    assert decide(
        tmp_path,
        "test_a.py::test_a[1]",
        "./test_a.py::test_a[2]",
        "test_a.py::test_a[3]",
        "test_a.py" + last,
    )


@pytest.mark.parametrize(
    "first,second",
    [
        ("::test_a", "::test_a"),
        ("::test_a[a::b]", "::test_a[a::b]"),
        ("::test_a[a::b]", "::test_a"),
        ("::TestA", "::TestA::test_it"),
        ("::TestA::test_it[0]", "::TestA"),
        ("", "::test_a"),
        ("::test_a", ""),
        ("::test_a", "::"),
    ],
)
def test_ambiguous_selectors_are_rejected_in_preflight(tmp_path, first, second):
    write(tmp_path / "test_a.py", "raise AssertionError('early import')")
    assert decide(tmp_path, "test_a.py" + first, "./test_a.py" + second)


@pytest.mark.parametrize(
    ("source", "risk"),
    [
        ("def pytest_collect_file(file_path): pass", "pytest_collect_file"),
        ("def pytest_collect_directory(path): pass", "pytest_collect_directory"),
        ("def pytest_ignore_collect(collection_path): pass", "pytest_ignore_collect"),
        ("def pytest_pycollect_makeitem(name): pass", "pytest_pycollect_makeitem"),
        ("def pytest_collection_finish(session): pass", "pytest_collection_finish"),
        (
            (
                "import pytest\n"
                "@pytest.hookimpl(specname='pytest_collection_modifyitems')\n"
                "def pytest_alias(items): pass"
            ),
            "pytest_collection_modifyitems",
        ),
        ("collect_ignore = ['test_*.py']", "collect_ignore"),
        ("collect_ignore_glob = ['test_*.py']", "collect_ignore_glob"),
    ],
)
def test_registered_collection_extensions(tmp_path, source, risk):
    write(tmp_path / "conftest.py", source)
    assert risk in decide(tmp_path, "--dist=worksteal")


@pytest.mark.parametrize(
    "source",
    [
        "collect_ignore = 'test_a.py'",
        "from pathlib import Path\ncollect_ignore = [Path('test_a.py')]",
        "collect_ignore = ['../test_a.py']",
        "collect_ignore = [str('test_a.py')]",
        "collect_ignore = []\nif False: collect_ignore.append('test_a.py')",
        "collect_ignore = []\nalias = collect_ignore",
        "collect_ignore = []\nif False: globals()['collect_ignore'].clear()",
        "collect_ignore = []\nmatch []:\n    case [collect_ignore]: pass",
        "class Paths(list):\n    def __iter__(self): assert False\ncollect_ignore = Paths()",
        "collect_ignore = []\ncollect_ignore_glob = []",
    ],
)
def test_unsupported_collect_ignore_stays_serial_even_with_placement(tmp_path, source):
    write(tmp_path / "conftest.py", source)
    assert "collect_ignore" in decide(tmp_path, "--dist=loadfile")


@pytest.mark.parametrize(
    "flag",
    [
        "import os\nENABLED = 'PYTEST_BURST_WORKER' in os.environ",
        "import sys\nENABLED = sys.version_info[:2] >= (3, 14)\nif False: ENABLED = True",
        "import sys\nENABLED = sys.version_info[:2] >= (3, 14)\ndel __file__",
    ],
)
def test_collect_ignore_requires_a_verifiable_version_flag(tmp_path, flag):
    write(tmp_path / "compat.py", flag)
    write(
        tmp_path / "conftest.py",
        """
        from compat import ENABLED
        collect_ignore = []
        if not ENABLED:
            collect_ignore.extend(["test_a.py"])
        """,
    )
    assert "collect_ignore" in decide(tmp_path, "--dist=worksteal")


def test_collect_ignore_does_not_enable_other_hooks_or_hide_conftests(tmp_path):
    conftest = tmp_path / "conftest.py"
    settings = "collect_ignore = ['pkg/conftest.py']\n"
    write(conftest, settings + "def pytest_configure(config): pass")
    assert "pytest_configure" in decide(tmp_path, "--dist=worksteal")
    write(conftest, settings)
    write(tmp_path / "pkg/conftest.py", "raise AssertionError('early import')")
    assert "unloaded conftest" in decide(tmp_path, "--dist=loadscope")


@pytest.mark.parametrize(
    "source",
    [
        "def pytest_collection_modifyitems(config, items): print(config.option.verbose)",
        "def pytest_collection_modifyitems(config, items): items[:config.getoption('verbose')] = []",
        "import pytest as config\ndef pytest_collection_modifyitems(items): config.hook.pytest_deselected(items=items)",
        "import os\ndef pytest_collection_modifyitems(items): items.sort(key=lambda i: os.getenv(i.name))",
        "def helper(): pass\ndef pytest_collection_modifyitems(items): helper()",
        "seen = None\ndef pytest_collection_modifyitems(items):\n    global seen\n    seen = items",
        "def pytest_collection_modifyitems(items): items[0]._nodeid = 'changed'",
        "def len(items): return 1\ndef pytest_collection_modifyitems(items): items.pop(len(items))",
        "import pytest\n@pytest.hookimpl(wrapper=True)\ndef pytest_collection_modifyitems(items): yield",
        "if True:\n    def pytest_collection_modifyitems(items): items.clear()",
    ],
    ids=[
        "print",
        "options",
        "global-config",
        "environment",
        "helper",
        "global",
        "nodeid",
        "shadow",
        "wrapper",
        "conditional",
    ],
)
def test_modifyitems_outside_the_automatic_subset(tmp_path, source):
    write(tmp_path / "conftest.py", source)
    assert "pytest_collection_modifyitems" in decide(tmp_path, "--dist=worksteal")


def test_automatic_placement_requires_one_project_hook_and_never_runs_it(tmp_path):
    hook = "def pytest_collection_modifyitems(items): assert False"
    write(tmp_path / "conftest.py", hook)
    write(tmp_path / "test_a.py", "raise AssertionError('early import')")
    assert decide(tmp_path, "--dist=worksteal") is None
    write(tmp_path / "tests/conftest.py", hook)
    assert "pytest_collection_modifyitems" in decide(tmp_path, "--dist=worksteal")
    assert decide(tmp_path, "--dist=loadscope") is None


def test_builtin_terminal_progress_allows_parallel_dispatch(tmp_path):
    pytest.importorskip("_pytest.terminalprogress")
    # Exercise the Windows default on other platforms too.
    assert decide(tmp_path, "-p", "terminalprogress") is None


def test_unknown_plugin_even_without_a_collection_hook(tmp_path):
    write(
        tmp_path / "pytest_burst_extra.py", "def pytest_report_header(): return 'extra'"
    )
    write(tmp_path / "conftest.py", "pytest_plugins = ['pytest_burst_extra']")
    assert "pytest_burst_extra" in decide(tmp_path)


def test_known_plugin_requires_its_entry_point_and_exact_effective_hooks(tmp_path):
    plugin = tmp_path / "pytest_mock/__init__.py"
    write(
        plugin, "def pytest_addoption(parser): pass\ndef pytest_configure(config): pass"
    )
    # Even if pytest-mock is installed, a local module can shadow its package.
    assert "pytest_mock" in decide(tmp_path, "-p", "pytest_mock")
    info = tmp_path / "pytest_mock-3.0.dist-info"
    write(info / "METADATA", "Name: pytest-mock\nVersion: 3.0\n")
    write(info / "entry_points.txt", "[pytest11]\npytest_mock = pytest_mock\n")
    assert decide(tmp_path, "-p", "pytest_mock") is None
    with plugin.open("a") as stream:
        stream.write(
            "\nimport pytest\n"
            "@pytest.hookimpl(specname='pytest_collection_modifyitems')\n"
            "def pytest_alias(items): items.clear()\n"
        )
    assert "pytest_mock" in decide(tmp_path, "-p", "pytest_mock")


def test_unknown_fixture_only_plugin_stays_serial(tmp_path):
    write(
        tmp_path / "extra.py", "import pytest\n@pytest.fixture\ndef data(): return 42"
    )
    assert "unknown pytest plugin extra" in decide(tmp_path, "-p", "extra")


def test_benchmark_probe_must_reach_workers_and_only_observe_execution(
    tmp_path, monkeypatch
):
    source = (
        Path(__file__).resolve().parents[2] / "benchmarks/probe/burst_bench_probe.py"
    )
    probe = tmp_path / source.name
    probe.write_bytes(source.read_bytes())
    monkeypatch.setenv("BURST_BENCH_TRACE", str(tmp_path))
    assert decide(tmp_path, plugins=probe.stem) is None
    # A controller-only plugin won't trace worker execution.
    assert probe.stem in decide(tmp_path, "-p", probe.stem)
    with probe.open("a") as stream:
        stream.write("\ndef pytest_collection_modifyitems(items): items.clear()\n")
    assert probe.stem in decide(tmp_path, plugins=probe.stem)


def test_looponfail_must_be_inactive_and_have_only_known_hooks(tmp_path):
    # This second entry point remains registered even with -p no:xdist.
    write(tmp_path / "xdist/__init__.py", "")
    plugin = tmp_path / "xdist/looponfail.py"
    write(
        plugin,
        """
        def pytest_addoption(parser):
            parser.addoption("--looponfail", action="store_true")

        def pytest_cmdline_main(config):
            pass
        """,
    )
    args = ("-p", "no:xdist", "-p", "xdist.looponfail")
    assert decide(tmp_path, *args) is None
    assert "--looponfail" in decide(tmp_path, *args, "--looponfail")
    write(plugin, plugin.read_text() + "\ndef pytest_collection_finish(): pass\n")
    assert "xdist.looponfail" in decide(tmp_path, *args)


@pytest.mark.parametrize(
    ("args", "risk"),
    [
        (["--lf"], "--last-failed"),
        (["--nf"], "--new-first"),
        (["--sw"], "--stepwise"),
        (["--ignore=//host/share"], "--ignore"),
        (["--ignore-glob=//host/share/*"], "--ignore-glob"),
        (["--doctest-modules", "--doctest-glob=*.rst"], "--doctest-glob"),
        (["--pyargs"], "--pyargs"),
        (["-x"], "--maxfail"),
        (["--maxfail=2"], "--maxfail"),
        (["-p", "no:python"], "Python collector"),
        (["-o", "python_files=spec[ab].py"], "python_files"),
    ],
)
def test_effective_options(tmp_path, args, risk):
    assert risk in decide(tmp_path, *args)


@pytest.mark.parametrize(
    ("setting", "risk"),
    [
        ("addopts = --ff", "--failed-first"),
        ("norecursedirs = generated[0-9]", "norecursedirs"),
        ("unexpected_key = yes", "unexpected_key"),
    ],
)
def test_configuration(tmp_path, setting, risk):
    write(tmp_path / "pytest.ini", f"[pytest]\n{setting}\n")
    assert risk in decide(tmp_path)


@pytest.mark.skipif(pytest.version_tuple[:2] < (9, 1), reason="added in pytest 9.1")
def test_zero_warning_threshold_is_still_a_suite_wide_limit(tmp_path):
    assert "--max-warnings" in decide(tmp_path, "--max-warnings=0")
    write(tmp_path / "pytest.ini", "[pytest]\nmax_warnings = 0\n")
    assert "--max-warnings" in decide(tmp_path)
