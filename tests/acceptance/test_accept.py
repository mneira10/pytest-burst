"""Check the installed pytest-accept entry point against regular pytest."""

from importlib.metadata import entry_points, version
from textwrap import dedent
from xml.etree import ElementTree

import pytest

from .project import BURST, SERIAL, XDIST, run

requires_accept = pytest.mark.skipif(
    not entry_points(group="pytest11", name="accept")
    or version("pytest-accept") != "0.3.1",
    reason="requires pytest-accept 0.3.1",
)


@requires_accept
@pytest.mark.parametrize(
    "runner", [SERIAL, XDIST, *BURST, "plugin-explicit", "native-explicit"]
)
def test_read_only_comparisons(tmp_path, runner):
    args = ("-p", "no:timeout") if runner in BURST else ("-p", "accept")
    if runner.endswith("-explicit"):
        runner = runner.removesuffix("-explicit")
        args = ("--disable-plugin-autoload", "-p", "burst", *args, "--dist=loadfile")
    source = """
        import os
        from pathlib import Path
        import pytest
        import pytest_accept as accept
        from probe import record, wait_for

        def test_snapshot(request):
            record(request)
            config = request.config
            assert config.pluginmanager.getplugin("accept") is accept
            assert config.option.doctest_continue_on_failure is True
            assert config.stash[accept.session_ref_key] is request.session
            assert accept.file_hashes_key not in request.session.stash
            assert any(isinstance(p, accept.XDistHooks)
                       for p in config.pluginmanager.get_plugins()) == (
                config.pluginmanager.hasplugin("xdist")
            )
            with pytest.raises(AssertionError):
                assert 2 + 2 == 5
            assert ("==", 4, 5) in config.stash[accept.recent_failure_key]
            if worker := os.environ.get("PYTEST_XDIST_WORKER"):
                Path(worker).touch()
                wait_for(lambda: Path("gw0").exists() and Path("gw1").exists(),
                         "both workers must run a comparison")
            if Path(__file__).stem == "spec_bad":
                assert 1 + 1 == 3
    """
    files = {
        "pytest.ini": "[pytest]\npython_files = spec_*.py\n",
        "spec_good.py": source,
        "spec_bad.py": source,
        "spec_bad.py.new": "existing snapshot",
        "test_other.py": "raise AssertionError('outside python_files')",
        "examples.txt": ">>> assert False\n",
        "test_examples.rst": ">>> assert False\n",
    }
    result = run(tmp_path, runner, files, *args, "--junitxml=report.xml")
    result.check(1, ["spec_good.py::test_snapshot", "spec_bad.py::test_snapshot"])
    assert "falling back" not in result.output
    if runner != "serial":
        result.check_workers()
    cases = ElementTree.parse(tmp_path / "report.xml").findall(".//testcase")
    assert len(cases) == 2
    assert [c.get("classname") for c in cases if c.find("failure") is not None] == [
        "spec_bad"
    ]
    assert (tmp_path / "spec_bad.py").read_text() == dedent(source)
    assert (tmp_path / "spec_bad.py.new").read_text() == "existing snapshot"
    assert not (tmp_path / "spec_good.py.new").exists()


def check_serial(result, runner, reason):
    assert all(e.worker is None and e.burst is None for e in result.events)
    assert "burst: gw" not in result.output
    if runner in BURST:
        assert f"falling back to regular pytest: {reason}" in result.output


@requires_accept
@pytest.mark.parametrize("runner", [SERIAL, *BURST])
@pytest.mark.parametrize("copy", [False, True])
def test_accept_updates_once(tmp_path, runner, copy):
    source = """\
        from probe import record
        def test_snapshot(request):
            record(request)
            assert 1 + 1 == 3
    """
    files = {"test_values.py": source}
    args = ("-p", "accept", "-p", "no:timeout")
    if copy:
        files["pytest.ini"] = "[pytest]\naddopts = --accept-copy\n"
    else:
        args += ("--accept",)
    result = run(tmp_path, runner, files, *args, trace=True)
    result.check(0, ["test_values.py::test_snapshot"])
    check_serial(result, runner, "pytest-accept updates")
    original = tmp_path / "test_values.py"
    updated = tmp_path / "test_values.py.new"
    if copy:
        assert original.read_text() == dedent(source)
    else:
        assert not updated.exists()
    assert (updated if copy else original).read_text() == dedent(source).replace(
        "== 3", "== 2"
    )


@requires_accept
@pytest.mark.parametrize("runner", [SERIAL, *BURST])
@pytest.mark.parametrize(
    ("filename", "args", "reason"),
    [
        ("test_default.txt", (), "possible doctest"),
        ("examples.rst", ("examples.rst",), "unsupported collection target"),
        ("examples.rst", ("--doctest-glob=*.rst",), "--doctest-glob"),
        ("examples.py", ("--doctest-modules",), "pytest-accept doctest"),
        (
            "examples.py",
            ("--doctest-modules", "--accept-copy"),
            "pytest-accept updates",
        ),
    ],
)
def test_doctest_continuation(tmp_path, runner, filename, args, reason):
    examples = """\
>>> from probe import record
>>> record(getfixture("request"))
>>> print("first mismatch")
expected
>>> print("second mismatch")
expected
"""
    if filename.endswith(".py"):
        examples = f'"""\n{examples}"""\n'
    result = run(
        tmp_path,
        runner,
        {filename: examples},
        "-p",
        "accept",
        "-p",
        "no:timeout",
        *args,
        trace=True,
    )
    assert result.status == 1 and "1 failed" in result.output
    assert len(result.events) == 1 and result.events[0].nodeid.startswith(filename)
    check_serial(result, runner, reason)
    assert result.output.count("DocTestFailure") == 2
    assert (tmp_path / filename).read_text() == examples
    copy = tmp_path / (filename + ".new")
    if "--accept-copy" in args:
        assert copy.read_text() == examples.replace(
            "expected", "first mismatch", 1
        ).replace("expected", "second mismatch")
    else:
        assert not copy.exists()


@requires_accept
@pytest.mark.parametrize(
    ("files", "args", "reason"),
    [
        (
            {"pytest_accept.py": "raise AssertionError('shadow imported')"},
            (),
            "local module shadows worker plugin accept",
        ),
        (
            {"astor.py": "raise AssertionError('shadow imported')"},
            (),
            "local module shadows pytest-accept dependency astor",
        ),
        (
            {
                "other-1.dist-info/METADATA": "Name: other\nVersion: 1\n",
                "other-1.dist-info/entry_points.txt": "[pytest11]\naccept = other\n",
                "other.py": "raise AssertionError('second entry point imported')",
            },
            (),
            "local entry point shadows worker plugin accept",
        ),
        (
            {},
            ("--disable-plugin-autoload", "-p", "burst", "-p", "pytest_accept"),
            "unknown pytest plugin pytest_accept",
        ),
        (
            {"conftest.py": "pytest_plugins = ['accept']"},
            ("--disable-plugin-autoload", "-p", "burst"),
            "pytest-accept needs -p accept",
        ),
    ],
)
def test_worker_loading(tmp_path, files, args, reason):
    if "conftest.py" in files and pytest.version_tuple < (9, 2):
        # Older pytest imports a module by this name, not the entry point.
        files["accept.py"] = ""
        reason = "unsupported pytest plugin accept (accept)"
    files["test_once.py"] = (
        "from probe import record\ndef test_once(request): record(request)"
    )
    result = run(tmp_path, "plugin", files, "-p", "no:timeout", *args, trace=True)
    result.check(0, ["test_once.py::test_once"])
    check_serial(result, "plugin", reason)


@requires_accept
def test_second_implementation_of_the_same_hook(monkeypatch):
    import pytest_accept
    from pytest_burst._plugins import identity_reason

    @pytest.hookimpl(specname="pytest_collect_file")
    def pytest_alias(file_path, parent):
        pass

    monkeypatch.setattr(pytest_accept, "pytest_alias", pytest_alias, raising=False)
    manager = pytest.PytestPluginManager()
    config = pytest.Config(manager)
    manager.load_setuptools_entrypoints("pytest11", name="accept")
    assert identity_reason(config, "accept", pytest_accept) == (
        "unsupported pytest-accept hook pytest_collect_file"
    )


@pytest.mark.parametrize(
    ("project", "release", "reason"),
    [
        ("pytest-accept", "0.3.0", "unsupported pytest-accept version 0.3.0"),
        ("pytest-accept", "0.3.2", "unsupported pytest-accept version 0.3.2"),
        ("other", "0.3.1", "unsupported pytest plugin accept"),
    ],
)
def test_unverified_entry_point(tmp_path, project, release, reason):
    info = f"{project}-{release}.dist-info"
    files = {
        f"{info}/METADATA": f"Name: {project}\nVersion: {release}\n",
        f"{info}/entry_points.txt": "[pytest11]\naccept = pytest_accept\n",
        "pytest_accept/__init__.py": "",
        "test_once.py": "from probe import record\ndef test_once(request): record(request)",
    }
    result = run(tmp_path, "native", files, "-p", "no:timeout", trace=True)
    result.check(0, ["test_once.py::test_once"])
    check_serial(result, "native", reason)
