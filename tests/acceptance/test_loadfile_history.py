"""Installed loadfile history with deterministic hints and real pytest reports."""

import json
import os
import subprocess
from pathlib import Path
from textwrap import dedent

import pytest

from .project import _command, run

FILES = [f"test_{key}.py" for key in "abcd"]
STORE = Path(".pytest_cache/d/pytest-burst/loadfile.json")
COLD = ("ac", "bd")
WARM = ("cb", "ad")


def test_repeated_ordered_selection_and_cache_controls(tmp_path):
    # Each ID occurs twice. A unit is identified by collection indices,
    # including after the same item becomes its own nextitem.
    (tmp_path / "conftest.py").write_text(
        dedent("""
        import pytest
        from pathlib import Path

        def pytest_collection_modifyitems(items):
            items.extend(items[:])

        @pytest.fixture(scope="session", autouse=True)
        def observe(request, worker_id):
            class Observer:
                def pytest_runtest_teardown(self, item, nextitem):
                    with Path(worker_id + ".log").open("a") as log:
                        print(item.nodeid, nextitem.nodeid if nextitem else "end", file=log)
            request.config.pluginmanager.register(Observer())
    """)
    )
    for name in FILES:
        (tmp_path / name).write_text("def test_same(): pass\n")

    def check(expected, *args, runner="native", **options):
        for path in tmp_path.glob("gw*.log"):
            path.unlink()
        command, env = _command(runner, ["--dist=loadfile", *args, *FILES])
        result = subprocess.run(
            command,
            check=False,
            cwd=tmp_path,
            env={**env, **options},
            timeout=45,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        assert result.returncode == 0, result.stdout
        assert "8 passed" in result.stdout and "falling back" not in result.stdout
        for worker, names in enumerate(expected):
            nodes = [f"test_{key}.py::test_same" for key in names for _ in range(2)]
            assert (tmp_path / f"gw{worker}.log").read_text().splitlines() == [
                f"{node} {following}"
                for node, following in zip(nodes, nodes[1:] + ["end"])
            ]

    path = tmp_path / STORE

    def check_saved(expected, *args, previous=None, **options):
        # Burst waits at most 25 ms to publish and can skip an update on a
        # slow or busy filesystem. Repeat the run from the same snapshot.
        # Every attempt must still use the expected schedule.
        for _ in range(5):
            if previous is not None:
                path.write_bytes(previous)
            check(expected, *args, **options)
            if path.exists() and path.read_bytes() != previous:
                return
        pytest.fail("loadfile history was not updated in five runs")

    check_saved(COLD)
    record = json.loads(path.read_bytes())
    assert len(record["nanos"]) == 4 and all(n > 0 for n in record["nanos"])
    # Keep the key learned from real collection. Avoid scheduling assertions
    # based on small wall time differences in a shared CI environment.
    record["nanos"] = [480_000_000, 120_000_000, 300_000_000, 20_000_000]
    previous = json.dumps(record).encode()
    path.write_bytes(previous)
    check(COLD, PYTEST_BURST_HISTORY="0")
    check(COLD, "-p", "no:cacheprovider")
    assert path.read_bytes() == previous
    check_saved(WARM, previous=previous, runner="plugin")
    check_saved(COLD, "--cache-clear", previous=previous)


@pytest.mark.parametrize(
    "fault, status",
    [
        ("failure", 1),
        ("crash", 3),
        pytest.param(
            "interrupt",
            2,
            marks=pytest.mark.skipif(os.name != "posix", reason="POSIX SIGINT"),
        ),
    ],
)
def test_unsuccessful_execution_preserves_snapshot(tmp_path, fault, status):
    source = "from probe import record\ndef test_once(request): record(request)"
    files = dict.fromkeys(FILES, source)
    files[FILES[0]] = f"""
        import os
        from pathlib import Path
        from probe import record, wait_for

        def test_once(request):
            record(request)
            if "{fault}" == "crash":
                os._exit(17)
            if "{fault}" == "interrupt":
                Path("interrupt-now").touch()
                wait_for(lambda: False, "not interrupted")
            assert False
    """
    path = tmp_path / STORE
    path.parent.mkdir(parents=True)
    previous = b'{"version":1,"selection":0,"nanos":[1,2,3,4]}'
    path.write_bytes(previous)
    result = run(
        tmp_path, "native", files, "--dist=loadfile", *FILES, interrupt=status == 2
    )
    assert result.status == status, result.output
    assert "falling back" not in result.output
    calls = [e.nodeid for e in result.events]
    assert "test_a.py::test_once" in calls and len(calls) == len(set(calls))
    assert path.read_bytes() == previous
