"""Exercise real pytest sessions, including deliberately unsafe controls."""

import json
import os
import py_compile
import sys

import pytest
import reuse_study as study

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux fork experiment")
FILE = "test_data.py"
LEFT = {FILE: [f"{FILE}::test_left"]}
RIGHT = {FILE: [f"{FILE}::test_rite"]}
SOURCES = {
    "suite/pytest.ini": "[pytest]\naddopts = -p study_plugin -k left\n",
    "suite/helper.py": "value = 1\n",
    "vendor/study_dep.py": "value = 1\n",
    "vendor/study_plugin.py": """import pytest

@pytest.fixture
def plugin_value():
    return 1
""",
    "suite/conftest.py": """import pytest

@pytest.fixture(scope="session")
def value():
    return 1
""",
    "suite/test_data.py": """import helper
import study_dep
from study_marker import body

def test_left(value, plugin_value, request):
    body(request.node.nodeid)
    assert value == plugin_value == helper.value == study_dep.value == 1

def test_rite(request):
    body(request.node.nodeid)
    assert False
""",
}


@pytest.fixture
def project(tmp_path):
    for path, source in SOURCES.items():
        file = tmp_path / path
        file.parent.mkdir(exist_ok=True)
        file.write_text(source, encoding="utf-8")
    return tmp_path


def edit(path):
    before = path.stat()
    text = path.read_text(encoding="utf-8")
    text = (
        text.replace("left", "rite")
        if path.suffix == ".ini"
        else text.replace("1", "2")
    )
    path.write_text(text, encoding="utf-8")
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert path.stat().st_size == before.st_size


def stale_pass(result):
    study.validate(result, LEFT)
    with pytest.raises(ValueError, match="status"):
        study.validate(result, LEFT, LEFT[FILE])


@pytest.mark.parametrize("path", SOURCES)
def test_same_size_same_mtime_edit_and_repair(project, path):
    selected = RIGHT if path.endswith(".ini") else LEFT
    with study.host(project, "fork") as fork, study.host(project, "inplace") as inplace:
        study.validate(fork(LEFT), LEFT)
        study.validate(inplace(LEFT), LEFT)
        edit(project / path)
        study.validate(
            study.once(project, "serial", selected), selected, selected[FILE]
        )
        study.validate(fork(selected), selected, selected[FILE])
        result = inplace(selected)
        if path not in ("suite/pytest.ini", "suite/conftest.py"):
            stale_pass(result)
        else:
            study.validate(result, selected, selected[FILE])
        (project / path).write_text(SOURCES[path], encoding="utf-8")
        study.validate(fork(LEFT), LEFT)


def test_preloaded_dependency_stays_stale_until_restart(project):
    with study.host(project, "preloaded") as run:
        study.validate(run(LEFT), LEFT)
        edit(project / "vendor/study_dep.py")
        study.validate(study.once(project, "exec", LEFT), LEFT, LEFT[FILE])
        stale_pass(run(LEFT))
    study.validate(study.once(project, "preloaded", LEFT), LEFT, LEFT[FILE])


def test_preexisting_bytecode_can_even_fool_a_fresh_interpreter(project):
    path = project / "vendor/study_dep.py"
    pyc = py_compile.compile(
        str(path),
        doraise=True,
        invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP,
    )
    with study.host(project, "fork") as run:
        study.validate(run(LEFT), LEFT)
        edit(path)
        stale_pass(run(LEFT))
        stale_pass(study.once(project, "exec", LEFT))
        os.unlink(pyc)
        study.validate(run(LEFT), LEFT, LEFT[FILE])
        study.validate(study.once(project, "serial", LEFT), LEFT, LEFT[FILE])


def test_deleted_import_is_collection_failure(project):
    with study.host(project, "fork") as run:
        study.validate(run(LEFT), LEFT)
        (project / "suite/helper.py").unlink()
        result = run(LEFT)
        serial = study.once(project, "serial", LEFT)
        assert result["status"] == serial["status"] == 2
        assert result["bodies"] == serial["bodies"] == []
        events = list(map(json.loads, result["wire"].splitlines()))
        assert events[1]["nodeids"] == []
        assert events[2]["type"] == "collect_report"
        assert events[2]["data"]["outcome"] == "failed"
        with pytest.raises(ValueError, match="status"):
            study.validate(result, LEFT)


def test_run_state_and_fixture_lifetime(project):
    (project / "suite/test_data.py").write_text(
        """import builtins
import os
from pathlib import Path
import pytest
from study_marker import body

@pytest.fixture(scope="session")
def guard(worker_id, testrun_uid):
    assert worker_id == "gw0"
    with Path("lifetime").open("a") as log:
        print("start", testrun_uid, file=log)
        yield
        print("end", testrun_uid, file=log)

def test_left(guard, request):
    body(request.node.nodeid)
    assert "BURST_POISON" not in os.environ and not hasattr(builtins, "poison")
    os.environ["BURST_POISON"] = "1"
    builtins.poison = True
""",
        encoding="utf-8",
    )
    with study.host(project, "fork") as run:
        first, second = run(LEFT), run(LEFT)
        study.validate(first, LEFT)
        study.validate(second, LEFT)
        assert "pytest" in study.timings(first)
        assert "pytest" not in study.timings(second)
        assert first["pid"] != second["pid"]
        assert first["uid"] != second["uid"]
        assert (project / "suite/lifetime").read_text().splitlines() == [
            f"{phase} {r['uid']}" for r in (first, second) for phase in ("start", "end")
        ]
    with study.host(project, "inplace") as run:
        study.validate(run(LEFT), LEFT)
        study.validate(run(LEFT), LEFT, LEFT[FILE])


def test_aborted_child_cannot_replay_last_result(project, capfd):
    with (
        pytest.raises(RuntimeError, match="before completion"),
        study.host(project, "fork") as run,
    ):
        study.validate(run(LEFT), LEFT)
        (project / "suite/test_data.py").write_text("import os; os._exit(7)\n")
        run(LEFT)
    assert "worker exit code 7" in capfd.readouterr().err


def test_hung_child_aborts_the_series(project, monkeypatch):
    with (
        pytest.raises(TimeoutError, match="fork request timed out"),
        study.host(project, "fork") as run,
    ):
        study.validate(run(LEFT), LEFT)
        (project / "suite/test_data.py").write_text("import time; time.sleep(60)\n")
        monkeypatch.setattr(study, "TIMEOUT", 0.2)
        run(LEFT)


def test_reject_bad_evidence(project):
    result = study.once(project, "exec", LEFT)
    study.validate(result, LEFT)
    row = study.timings(result)
    assert row["first"] == row["dispatch"] + row["init"] + row["pickup"]
    with pytest.raises(ValueError, match="timestamps"):
        study.timings(dict(result, ready=result["end"] + 1))
    with pytest.raises(ValueError, match="bodies"):
        study.validate(dict(result, bodies=result["bodies"] * 2), LEFT)
    events = result["wire"].splitlines()
    for bad in (events[:-1], events[:3] + events[4:], events + events[-1:]):
        with pytest.raises(ValueError):
            study.validate(dict(result, wire="\n".join(bad)), LEFT)
