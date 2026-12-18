"""Check reporting and shutdown at the installed CLI boundary."""

import os
import subprocess
import xml.etree.ElementTree as ET
from textwrap import dedent

import pytest


def run(tmp_path, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
    env.pop("PYTHONPATH", None)
    env.update(
        PYTEST_XDIST_AUTO_NUM_WORKERS="2",
        PYTEST_ADDOPTS="-p no:xdist -p no:xdist.looponfail",
    )
    return subprocess.run(
        args,
        cwd=tmp_path,
        check=False,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=30,
    )


@pytest.mark.parametrize(
    "launcher", [("burst",), ("pytest", "-n", "auto", "--dist=worksteal")]
)
def test_one_junit_suite_for_multiple_files(tmp_path, launcher):
    (tmp_path / "test_ok.py").write_text(
        dedent("""
            import os
            import pytest

            def test_pass():
                assert os.environ.get("PYTEST_BURST_WORKER") == "1"

            @pytest.mark.skip(reason="offline")
            def test_skip():
                pass
        """)
    )
    (tmp_path / "test_bad.py").write_text("def test_failure():\n    assert 2 == 3\n")
    result = run(tmp_path, *launcher, "--junitxml=results.xml")
    assert result.returncode == 1, result.stdout
    (suite,) = ET.parse(tmp_path / "results.xml").getroot().findall("testsuite")
    assert suite.get("tests") == "3", result.stdout
    assert suite.get("failures") == "1", result.stdout
    assert suite.get("skipped") == "1", result.stdout
    cases = {case.get("name"): case for case in suite.findall("testcase")}
    assert set(cases) == {"test_pass", "test_skip", "test_failure"}
    assert cases["test_skip"].find("skipped").get("message") == "offline"
    failure = cases["test_failure"].find("failure")
    assert failure.get("message") == "assert 2 == 3"
    assert "assert 2 == 3" in failure.text


def test_session_teardown_failure_cannot_pass_or_replay(tmp_path):
    (tmp_path / "test_finalizer.py").write_text(
        dedent("""
            import pytest

            @pytest.fixture(scope="session")
            def session_store():
                yield
                raise RuntimeError("closing the session store failed")

            def test_once(session_store):
                with open("runs", "a") as log:
                    log.write("x")
        """)
    )
    result = run(tmp_path, "burst", "-n", "1")
    assert result.returncode != 0, result.stdout
    assert "closing the session store failed" in result.stdout
    assert (tmp_path / "runs").read_text() == "x"


@pytest.mark.parametrize("workers", ["auto", "0"])
def test_native_worker_limit_and_serial_override(tmp_path, workers):
    (tmp_path / "test_count.py").write_text(
        dedent("""
            import os
            from pathlib import Path

            def test_count(worker_id):
                count = os.environ.get("PYTEST_XDIST_WORKER_COUNT", "0")
                Path("identity").write_text(f"{worker_id}:{count}")
        """)
    )
    result = run(tmp_path, "burst", "-n", workers, "--maxprocesses=1")
    assert result.returncode == 0, result.stdout
    expected = "gw0:1" if workers == "auto" else "master:0"
    assert (tmp_path / "identity").read_text() == expected


def test_crash_drains_surviving_session_and_never_retries(tmp_path):
    (tmp_path / "conftest.py").write_text(
        dedent("""
            from pathlib import Path
            from time import monotonic, sleep
            import pytest

            @pytest.fixture
            def wait_for():
                def wait(filename):
                    deadline = monotonic() + 10
                    while not Path(filename).exists():
                        assert monotonic() < deadline, filename
                        sleep(0.01)
                return wait
        """)
    )
    (tmp_path / "test_crash.py").write_text(
        dedent("""
            import os

            def test_crash(wait_for):
                wait_for("started")
                with open("crash", "a") as log:
                    log.write("x")
                os._exit(17)
        """)
    )
    (tmp_path / "test_survivor.py").write_text(
        dedent("""
            from pathlib import Path
            import pytest

            @pytest.fixture(scope="session")
            def store():
                Path("started").touch()
                yield
                Path("closed").touch()

            def test_survive(store, wait_for):
                wait_for("crash")
        """)
    )
    result = run(tmp_path, "pytest", "-n", "auto", "--dist=worksteal")
    assert result.returncode == 3, result.stdout
    assert (tmp_path / "crash").read_text() == "x"
    assert (tmp_path / "closed").exists(), result.stdout
