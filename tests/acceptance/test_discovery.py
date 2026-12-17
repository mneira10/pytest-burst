"""Compare actual calls on the installed discovery path with plain pytest."""

import os

import pytest

from .project import BURST, run

ITEM = """
    from probe import record

    def test_item(request):
        record(request)
"""

POISON = 'raise AssertionError("excluded module imported")'


def compare(tmp_path, files, *args, runner="plugin", fallback=None, status=0):
    # Separate projects keep the call ledger independent of reports and caches.
    def invoke(launcher):
        root = tmp_path / launcher
        paths = [arg.replace("{root}", str(root)) for arg in args]
        return run(root, launcher, files, *paths, trace=True)

    serial = invoke("serial")
    assert serial.status == status, serial.output
    result = invoke(runner)
    result.check(status, [event.nodeid for event in serial.events])
    if fallback is not None:
        assert any(
            "falling back to regular pytest" in line and fallback in line
            for line in result.output.splitlines()
        ), result.output
        assert "burst: gw" not in result.output
        assert all(event.worker is None for event in result.events)
    else:
        assert "falling back" not in result.output
        assert all(event.worker for event in result.events)
    return result


@pytest.mark.parametrize("runner", BURST)
def test_initial_conftest_cannot_shadow_controller_imports(tmp_path, runner):
    # Pytest prepends tests/ when importing its conftest. On pytest 8.4,
    # hashlib may first be imported by Burst's controller.
    files = {
        "pytest.ini": "[pytest]\ntestpaths = tests\n",
        "tests/conftest.py": "",
        "tests/hashlib.py": POISON,
        "tests/test_ok.py": ITEM,
    }
    result = run(tmp_path, runner, files)
    result.check(0, ["tests/test_ok.py::test_item"])
    assert result.events[0].worker


@pytest.mark.parametrize("runner", BURST)
def test_custom_discovery_runs_each_selected_item_once_on_two_workers(tmp_path, runner):
    source = """
        import os
        from pathlib import Path
        import pytest
        from probe import record, wait_for

        @pytest.mark.parametrize("value", [1, 2])
        def test_value(request, value):
            record(request)
            worker = os.environ.get("PYTEST_XDIST_WORKER")
            if worker:
                Path(worker).touch()
                wait_for(lambda: Path("gw0").exists() and Path("gw1").exists(),
                         "second worker did not run")
    """
    files = {
        "pytest.ini": """
            [pytest]
            testpaths = suite
            python_files = spec_?.py *_spec.py
            norecursedirs = generated* suite/vendor
            addopts = --ignore=suite/./unused
        """,
        "suite/spec_a.py": source,
        "suite/deep/b_spec.py": source,
        "suite/test_default.py": POISON,
        "suite/spec_ab.py": POISON,
        "suite/generated1/conftest.py": POISON,
        "suite/vendor/spec_c.py": POISON,
        "suite/unused/conftest.py": POISON,
        "suite/skip/deep/conftest.py": POISON,
        "suite/deep/z_spec.py": POISON,
        "suite/deep/test_skip.txt": ">>> raise AssertionError('ignored doctest')",
        "suite/deep/spec_d.py": POISON,
        "suite/env/pyvenv.cfg": "",
        "suite/env/conftest.py": POISON,
        "suite/env/spec_e.py": POISON,
        "suite/conda/conda-meta/history": "",
        "suite/conda/spec_f.py": POISON,
        "suite/__pycache__/spec_g.py": POISON,
        "spec_h.py": POISON,
    }
    result = compare(
        tmp_path,
        files,
        "--ignore=suite/deep/../deep/spec_d.py",
        "--ignore-glob=suite/sk?p",
        "--ignore-glob=*/z_spec.py",
        "--ignore-glob=*/test_skip.txt",
        runner=runner,
    )
    result.check_workers()
    result.check_calls(
        [
            f"{path}::test_value[{value}]"
            for path in ("suite/spec_a.py", "suite/deep/b_spec.py")
            for value in (1, 2)
        ]
    )


def test_paths_replace_defaults_and_ignore_globs_are_cwd_relative(tmp_path):
    files = {
        "build/pkg/deep/spec_a.py": ITEM,
        ".hidden/pkg/spec_b.py": ITEM,
        "other/spec_c.py": POISON,
        "ignored/pkg/spec_d.py": POISON,
        "pkg/spec_e.py": POISON,
        "build/pkg/conda-meta": "a regular file, not a Conda directory",
    }
    result = compare(
        tmp_path,
        files,
        "-o",
        "python_files=pkg/*/spec_?.py pkg/spec_?.py",
        "-o",
        "norecursedirs=ignored",
        "--ignore-glob=" + os.path.join("pkg", "spec_?.py"),
    )
    result.check_calls(
        [
            "build/pkg/deep/spec_a.py::test_item",
            ".hidden/pkg/spec_b.py::test_item",
        ]
    )


def test_native_absolute_paths_and_literal_brackets(tmp_path):
    files = {
        "suite/spec_a.py": ITEM,
        "suite/spec_b.py": POISON,
        "suite/sub/spec_c.py": POISON,
        "suite/literal[1]/conftest.py": POISON,
        "suite/literal1/spec_d.py": ITEM,
    }
    result = compare(
        tmp_path,
        files,
        "-o",
        "python_files=spec_*.py",
        "--ignore=" + os.path.join("{root}", "suite", "spec_b.py"),
        "--ignore-glob=" + os.path.join("{root}", "suite", "*", "spec_c.py"),
        "--ignore=suite/literal[1]",
    )
    result.check_calls(
        ["suite/spec_a.py::test_item", "suite/literal1/spec_d.py::test_item"]
    )


def test_platform_case_and_separator_rules(tmp_path):
    files = {"pkg/spec_a.py": ITEM, "pkg/spec_b.py": ITEM, "pkg/spec_c.py": ITEM}
    result = compare(
        tmp_path,
        files,
        "-o",
        "python_files=pkg/spec_?.py",
        r"--ignore=pkg\spec_a.py",
        "--ignore-glob=PKG/SPEC_B.PY",
    )
    letters = "c" if os.name == "nt" else "abc"
    result.check_calls([f"pkg/spec_{letter}.py::test_item" for letter in letters])


def test_explicit_files_nodes_and_directories_bypass_exclusions(tmp_path):
    files = {
        "pytest.ini": "[pytest]\npython_files = spec_*.py\nnorecursedirs = skip\n",
        "skip/manual.py": ITEM,
        "skip/node.py": """
            import pytest
            from probe import record

            @pytest.mark.parametrize("n", [0, 1], ids=["not selected", "a::b"])
            def test_id(request, n):
                record(request)
        """,
        "dir/skip/spec_keep.py": ITEM,
        "dir/skip/spec_drop.py": POISON,
        "dir/skip/manual.py": POISON,
    }
    node = "skip/node.py::test_id[a::b]"
    result = compare(
        tmp_path,
        files,
        "--ignore=skip/manual.py",
        "--ignore-glob=skip/*.py",
        "--ignore=dir/skip",
        "--ignore=dir/skip/spec_drop.py",
        "skip/manual.py",
        node,
        "dir/skip",
    )
    result.check_calls(
        [
            "skip/manual.py::test_item",
            node,
            "dir/skip/spec_keep.py::test_item",
        ]
    )


@pytest.mark.parametrize(
    "args",
    [
        ("-o", "python_files="),
        ("--ignore-glob=*.py",),
        ("-o", "python_files=spec*.py", "-k", "absent"),
    ],
)
def test_no_matching_items_exit_five(tmp_path, args):
    compare(tmp_path, {"spec.py": ITEM, "test_one.py": ITEM}, *args, status=5)


@pytest.mark.parametrize(
    ("args", "reason"),
    [
        (("-o", "python_files=spec_[ab].py"), "python_files"),
        (("-o", "norecursedirs=skip[12]"), "norecursedirs"),
        (("--ignore-glob=spec_[bc].py",), "--ignore-glob"),
        (("--collect-in-virtualenv",), "--collect-in-virtualenv"),
    ],
)
def test_unsupported_options_fall_back_before_dispatch(tmp_path, args, reason):
    files = {"pytest.ini": "[pytest]\npython_files = spec_*.py\n", "spec_a.py": ITEM}
    compare(tmp_path, files, *args, fallback=reason)


def test_ambiguous_walked_path_falls_back_before_any_dispatch(tmp_path):
    files = {"spec_a.py": ITEM, "z[1]/spec_z.py": ITEM}
    compare(tmp_path, files, "-o", "python_files=spec*.py", fallback="ambiguous")


def test_duplicate_import_names_do_not_hide_pytest_collection_errors(tmp_path):
    files = {"one/spec.py": ITEM, "two/spec.py": ITEM}
    result = compare(
        tmp_path,
        files,
        "-o",
        "python_files=spec.py",
        status=2,
        fallback="import collision",
    )
    assert not result.events
    assert "import file mismatch" in result.output


def test_ignored_duplicate_basename_does_not_require_fallback(tmp_path):
    files = {"one/spec.py": ITEM, "two/spec.py": POISON}
    result = compare(
        tmp_path,
        files,
        "-o",
        "python_files=spec.py",
        "--ignore=two/spec.py",
    )
    result.check_calls(["one/spec.py::test_item"])


@pytest.mark.parametrize("location", ["conftest.py", "build/nested/conftest.py"])
def test_file_ignores_cannot_hide_collection_hooks(tmp_path, location):
    files = {
        "pytest.ini": "[pytest]\npython_files = spec_*.py\nnorecursedirs = vendor\n",
        "spec_a.py": ITEM,
        "build/nested/spec_b.py": ITEM,
        location: """
            def pytest_collection_modifyitems(items):
                if len(items) == 2:
                    items[:] = [item for item in items if "spec_b" in item.nodeid]
        """,
    }
    fallback = None if location == "conftest.py" else "unloaded conftest"
    result = compare(tmp_path, files, f"--ignore={location}", fallback=fallback)
    result.check_calls(["build/nested/spec_b.py::test_item"])


def test_conftest_exclusions_still_require_pytest(tmp_path):
    files = {
        "conftest.py": "collect_ignore_glob = ['spec_drop*.py']",
        "spec_keep.py": ITEM,
        "spec_drop.py": POISON,
    }
    result = compare(
        tmp_path,
        files,
        "-o",
        "python_files=spec*.py",
        "--ignore=unused",
        fallback="collect_ignore_glob",
    )
    result.check_calls(["spec_keep.py::test_item"])


@pytest.mark.parametrize("testpaths", ["", "other"])
def test_workers_must_not_load_an_unseen_initial_conftest(tmp_path, testpaths):
    # A worker starts pytest without the explicit selector. Its initial
    # conftests can change even a file outside those directories.
    directory = testpaths or "tests_unselected"
    files = {
        "pytest.ini": f"[pytest]\ntestpaths = {testpaths}\n",
        "chosen/manual.py": ITEM,
        f"{directory}/conftest.py": "def pytest_collection_modifyitems(items): items.clear()",
    }
    result = compare(
        tmp_path,
        files,
        f"--ignore={directory}",
        "chosen/manual.py",
        fallback="conftest.py",
    )
    result.check_calls(["chosen/manual.py::test_item"])


@pytest.mark.parametrize("ignored", [True, False])
def test_symlinked_file_requires_fallback_unless_excluded(tmp_path, ignored):
    for name in ("serial", "plugin"):
        root = tmp_path / name
        root.mkdir()
        try:
            (root / "spec_link.py").symlink_to("other.py")
        except OSError as error:
            pytest.skip(f"cannot create symlink: {error}")
    args = ["--ignore=spec_link.py"] if ignored else []
    compare(
        tmp_path,
        {"spec_a.py": ITEM, "other.py": ITEM},
        "-o",
        "python_files=spec_*.py",
        *args,
        fallback=None if ignored else "symlink",
    )
