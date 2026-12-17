"""Check dispatch order, cache controls and execution through installed commands."""

import json
import os
import subprocess
from pathlib import Path
from textwrap import dedent

import pytest

STORE = Path(".pytest_cache/d/pytest-burst/durations.json")
PLUGIN = ("pytest", "-n", "auto", "--dist=worksteal")


@pytest.fixture
def project(tmp_path):
    (tmp_path / "pytest.ini").write_text("[pytest]\n")
    for name in ("other", "selected"):
        (tmp_path / f"test_{name}.py").write_text(
            dedent(f"""
                import os

                assert os.environ.get("PYTEST_BURST_WORKER") == "1"
                with open("order", "a") as log:
                    log.write("{name} ")

                def test_{name}():
                    with open("order", "a") as log:
                        log.write("ran-{name} ")
            """)
        )

    def invoke(*args, launcher=("burst",), **options):
        env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
        env.pop("PYTHONPATH", None)
        env.pop("TOX_ENV_DIR", None)
        env.update(
            PYTEST_XDIST_AUTO_NUM_WORKERS="1",
            PYTEST_ADDOPTS="-p no:xdist -p no:xdist.looponfail",
            **options,
        )
        order = tmp_path / "order"
        order.write_text("")
        result = subprocess.run(
            [*launcher, "-k", "selected and not private_value", *args],
            cwd=tmp_path,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, result.stdout
        assert "1 passed" in result.stdout, result.stdout
        return order.read_text().split()

    return invoke


COLD = ["other", "selected", "ran-selected"]
REPEAT = ["selected", "ran-selected", "other"]


def test_installed_repeat_uses_only_successful_files_and_respects_controls(
    project, tmp_path
):
    # The first file is collected but deselected. The second acquires the
    # only timing, so its priority on repeat is independent of wall time.
    assert project(launcher=PLUGIN) == COLD
    path = tmp_path / STORE
    assert len(json.loads(path.read_bytes())["entries"]) == 1
    assert project() == REPEAT
    saved = path.read_bytes()
    assert b"private_value" not in saved and b"test_selected" not in saved

    assert project(PYTEST_BURST_HISTORY="0") == COLD
    assert project("-p", "no:cacheprovider") == COLD
    assert path.read_bytes() == saved
    assert project("--cache-clear") == COLD


def test_changed_selection_content_and_corrupt_data_start_cold(project, tmp_path):
    assert project() == COLD
    for args in [
        ("-m", "not another_marker"),
        ("-k", "test_selected"),
        ("--deselect=other.py",),
        ("test_other.py", "test_selected.py::test_selected"),
    ]:
        assert project(*args) == COLD

    path = tmp_path / STORE
    assert len(json.loads(path.read_bytes())["entries"]) == 5
    source = tmp_path / "test_selected.py"
    source.write_text(source.read_text() + "# changed\n")
    assert project() == COLD
    path.write_text("{broken")
    assert project() == COLD
    assert project() == REPEAT


def test_unusable_cache_directory_still_runs_normally(project, tmp_path):
    # Works even as root or on Windows, where chmod does not model EACCES.
    directory = tmp_path / STORE.parent
    directory.parent.mkdir(parents=True)
    directory.write_text("occupied")
    assert project() == COLD
    assert directory.read_text() == "occupied"


def test_custom_project_cache_needs_no_writable_home(project, tmp_path):
    home = tmp_path / "unavailable"
    home.touch()
    args = ("-o", "cache_dir=.local-cache")
    assert project(*args, HOME=str(home), USERPROFILE=str(home)) == COLD
    assert (tmp_path / ".local-cache" / STORE.relative_to(".pytest_cache")).is_file()
    assert not (tmp_path / STORE).exists()
    assert project(*args) == REPEAT
