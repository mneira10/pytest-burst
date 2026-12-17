"""Exercise pytest's real temporary directories with both installed launchers."""

import pytest

from .project import BURST, XDIST, run


@pytest.mark.parametrize("runner", [XDIST, *BURST])
@pytest.mark.parametrize("mode", ["worksteal", "loadfile"])
def test_interleaved_worker_directories(tmp_path, runner, mode):
    base = tmp_path / "worker temp"
    base.mkdir()
    (base / "stale").touch()
    source = """
        from pathlib import Path
        from probe import record, wait_for

        def test_same_name(request, worker_id, pytestconfig):
            record(request)
            root = Path("../worker temp").resolve()
            assert worker_id in ("gw0", "gw1")
            assert not (root / "stale").exists()
            # Force gw1 to initialize its fixtures after gw0 has written data.
            if worker_id == "gw1":
                wait_for(Path("gw0").exists, "first worker never wrote")

            base = root / ("popen-" + worker_id)
            assert Path(pytestconfig.option.basetemp) == base
            store = request.getfixturevalue("store")
            temp = request.getfixturevalue("tmp_path")
            assert store.parent == temp.parent == base
            assert Path(str(request.getfixturevalue("tmpdir"))) == temp
            (temp / "owner").write_text(worker_id)
            Path(worker_id).touch()
            wait_for(Path("gw1").exists, "second worker never wrote")
            assert (temp / "owner").read_text() == worker_id
    """
    files = {
        "conftest.py": """
            import pytest

            @pytest.fixture(scope="session")
            def store(tmp_path_factory, worker_id):
                path = tmp_path_factory.mktemp("session", numbered=False)
                assert path.parent == tmp_path_factory.getbasetemp()
                (path / "owner").write_text(worker_id)
                yield path
                assert (path / "owner").read_text() == worker_id
                (path / "closed").touch()
        """,
        "test_a.py": source,
        "test_b.py": source,
    }
    result = run(
        tmp_path / "suite",
        runner,
        files,
        "-v",
        "--tb=short",
        "--numprocesses=auto",
        f"--dist={mode}",
        f"--basetemp={base}",
    )
    result.check(0, ["test_a.py::test_same_name", "test_b.py::test_same_name"])
    result.check_workers()
    assert "falling back" not in result.output
    for worker in ("gw0", "gw1"):
        store = base / f"popen-{worker}" / "session"
        assert (store / "closed").exists()
        assert (store / "owner").read_text() == worker


@pytest.mark.parametrize("runner", BURST)
def test_relative_addopts_base_across_files_with_one_worker(tmp_path, runner):
    source = """
        from pathlib import Path

        def test_file(store, tmp_path, worker_id):
            assert worker_id == "gw0"
            assert store.parent == tmp_path.parent == Path("../temp/popen-gw0").resolve()
            (store / Path(__file__).name).touch()
    """
    files = {
        "pytest.ini": "[pytest]\naddopts = --basetemp ../temp\n",
        "conftest.py": """
            import pytest

            @pytest.fixture(scope="session")
            def store(tmp_path_factory):
                return tmp_path_factory.mktemp("data", numbered=False)
        """,
        "test_a.py": source,
        "test_b.py": source,
    }
    result = run(tmp_path / "suite", runner, files, "-n1")
    assert result.status == 0, result.output
    assert "2 passed" in result.output
    store = tmp_path / "temp/popen-gw0/data"
    assert {p.name for p in store.iterdir()} == {"test_a.py", "test_b.py"}


@pytest.mark.parametrize("runner", BURST)
@pytest.mark.parametrize("args", [(), ("tests/test_keep.py::test_keep",)])
def test_collection_inside_base_falls_back_before_cleanup(tmp_path, runner, args):
    files = {
        "pytest.ini": "[pytest]\ntestpaths = tests\n",
        "tests/conftest.py": "import pytest\n@pytest.fixture\ndef number(): return 42",
        "tests/test_keep.py": """
            from probe import record

            def test_keep(request, number):
                record(request)
                assert number == 42
        """,
    }
    result = run(tmp_path, runner, files, "--basetemp=tests", *args)
    result.check(0, ["tests/test_keep.py::test_keep"])
    assert result.events[0].worker is None
    assert "falling back to regular pytest: --basetemp" in result.output
    assert (tmp_path / "tests/conftest.py").is_file()
    assert (tmp_path / "tests/test_keep.py").is_file()


@pytest.mark.parametrize("runner", BURST)
def test_serial_fallback_uses_original_factory(tmp_path, runner):
    files = {
        "test_stop.py": """
            from pathlib import Path
            import pytest
            from probe import record

            @pytest.mark.parametrize("case", [0, 1])
            def test_fail(request, tmp_path, case):
                record(request)
                assert tmp_path.parent == Path("../temp").resolve()
                pytest.fail(f"stop here {case}")
        """,
    }
    result = run(tmp_path / "suite", runner, files, "-x", "--basetemp=../temp")
    assert result.status == 1, result.output
    assert "collected 2 items" in result.output
    assert "Failed: stop here" in result.output
    assert "falling back to regular pytest: --maxfail" in result.output
    # A plugin can reorder the cases. Either must stop the serial run.
    (event,) = result.events
    assert event.nodeid in {"test_stop.py::test_fail[0]", "test_stop.py::test_fail[1]"}
    assert event.worker is None


@pytest.mark.parametrize("runner", BURST)
def test_pytest_rejects_ancestor_before_cleanup(tmp_path, runner):
    result = run(tmp_path / "suite", runner, {}, "--basetemp=..")
    result.check(4, [])
    assert "basetemp must not be empty" in result.output
    assert (tmp_path / "suite/conftest.py").is_file()


@pytest.mark.parametrize("runner", BURST)
def test_strict_warnings_keep_rewrites_and_user_errors(tmp_path, runner):
    files = {
        "pytest.ini": "[pytest]\nfilterwarnings = error\n",
        "test_rewrite.py": """
            from probe import record

            def test_assertion(request):
                record(request)
                value = []
                assert value
        """,
        "test_warning.py": """
            import warnings
            from probe import record

            def test_warning(request):
                record(request)
                warnings.warn("strict user warning")
        """,
    }
    result = run(tmp_path / "suite", runner, files, "--basetemp=../temp", "--tb=short")
    result.check(
        1, ["test_rewrite.py::test_assertion", "test_warning.py::test_warning"]
    )
    assert all(event.worker for event in result.events)
    assert "2 failed" in result.output
    assert "assert []" in result.output
    assert "UserWarning: strict user warning" in result.output
    assert "PytestAssertRewriteWarning" not in result.output
