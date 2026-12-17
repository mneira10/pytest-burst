"""Compare the installed pytest-randomly plugin in pytest, xdist and Burst."""

import json
import re
from importlib.metadata import entry_points
from typing import NamedTuple

import pytest

from .project import BURST, XDIST, run

pytestmark = pytest.mark.skipif(
    not entry_points(group="pytest11", name="randomly"),
    reason="requires pytest-randomly",
)

# Observe the real plugin in all three phases, independently of report replay.
# Unequal file sizes make the one-worker order sensitive to size-based sorting.
SAMPLE = """
    import json
    import os
    import random
    from pathlib import Path

    import pytest
    from probe import record, wait_for

    @pytest.fixture
    def draws(request):
        record(request, f"setup={random.getrandbits(64)}")
        yield
        record(request, f"teardown={random.getrandbits(64)}")

    @pytest.mark.parametrize("i", range(3))
    def test_sample(request, draws, i):
        record(request, f"call={random.getrandbits(64)}")
        config = request.config
        seed = config.getoption("randomly_seed")
        assert config.getoption("randomly_reset_seed")
        if hasattr(config, "workerinput"):
            assert config.workerinput["randomly_seed"] == seed
        order = [item.nodeid for item in request.session.items]
        shuffle = config.getoption("randomly_reorganize")
        record(request, json.dumps([seed, shuffle, order]))
        if not shuffle and os.environ.get("PYTEST_BURST_WORKER"):
            Path(os.environ["PYTEST_XDIST_WORKER"]).touch()
            wait_for(lambda: Path("gw0").exists() and Path("gw1").exists(),
                     "both workers must run a test")
"""
EXPECTED = [
    f"test_{module}.py::test_sample[{i}]"
    for module, count in (("a", 3), ("b", 2))
    for i in range(count)
]


class Samples(NamedTuple):
    seed: int
    draws: list[tuple[str, str]]
    order: list[str] | None


def samples(directory, runner, *args, addopts="", shuffle=True, single=False):
    files = {
        "pytest.ini": f"[pytest]\naddopts = {addopts}\n",
        "test_a.py": SAMPLE,
        "test_b.py": SAMPLE,
    }
    if runner not in BURST:
        args = ("-p", "randomly", *args)
    if single:
        args = ("-n1", *args)
    result = run(
        directory, runner, files, "--deselect=test_b.py::test_sample[2]", *args
    )
    assert result.status == 0, result.output
    calls = [e.nodeid for e in result.events if e.phase.startswith("call=")]
    assert sorted(calls) == EXPECTED
    assert "falling back" not in result.output
    if single:
        assert {e.worker for e in result.events} == {"gw0"}
    elif runner != "serial":
        result.check_workers()

    seed = int(re.search(r"Using --randomly-seed=(-?\d+)", result.output)[1])
    streaming = runner in BURST and not shuffle
    if runner in BURST:
        assert ("pytest-randomly reorders the full selection" in result.output) == (
            shuffle and not any(arg.startswith("--dist=") for arg in args)
        )
    snapshots = [e for e in result.events if e.phase.startswith("[")]
    assert len(snapshots) == len(EXPECTED)
    selection = None
    for event in snapshots:
        value, reorganize, order = json.loads(event.phase)
        assert value == seed and reorganize is shuffle
        if streaming:
            prefix = event.nodeid.split("::")[0]
            assert order == [node for node in EXPECTED if node.startswith(prefix)]
        elif selection is None:
            selection = order
        else:
            assert order == selection
    if runner == "serial" or single:
        assert selection == calls
    draws = sorted((e.nodeid, e.phase) for e in result.events if "=" in e.phase)
    assert len(draws) == 3 * len(EXPECTED)
    return Samples(seed, draws, selection)


@pytest.mark.parametrize("runner", [XDIST, *BURST])
@pytest.mark.parametrize("shuffle", [True, False])
def test_seeded_selection_and_phase_draws(tmp_path, runner, shuffle):
    flags = () if shuffle else ("--randomly-dont-reorganize",)
    expected = samples(
        tmp_path / "serial", "serial", "--randomly-seed=9", *flags, shuffle=shuffle
    )
    assert expected.seed == 9
    if shuffle:
        assert expected.order[0].startswith("test_b.py")
    else:
        assert expected.order == EXPECTED
    # Override an ini seed on the CLI. Also exercise explicit plugin loading
    # and a flag supplied only by addopts, which workers must not re-read.
    addopts = "--randomly-seed=0"
    if runner == "plugin":
        addopts += " --disable-plugin-autoload -p burst -p randomly " + " ".join(flags)
        flags = ()
    actual = samples(
        tmp_path / runner,
        runner,
        "--randomly-seed",
        "9",
        *flags,
        addopts=addopts,
        shuffle=shuffle,
    )
    assert actual.seed == expected.seed
    assert actual.draws == expected.draws
    if shuffle or runner == "xdist":
        assert actual.order == expected.order


def test_single_worker_keeps_randomized_order_across_unequal_files(tmp_path):
    args = ("--randomly-seed=9",)
    expected = samples(tmp_path / "serial", "serial", *args)
    assert samples(tmp_path / "burst", "native", *args, single=True) == expected


def test_generated_seed_and_last_replay_through_explicit_placement(tmp_path):
    cache = tmp_path / "cache"
    args = ("-o", f"cache_dir={cache}")
    first = samples(tmp_path / "first", "plugin", *args)
    assert json.loads((cache / "v" / "randomly_seed").read_text()) == first.seed
    replay = samples(
        tmp_path / "last",
        "native",
        "--dist=loadfile",
        *args,
        addopts="--randomly-seed=last",
    )
    assert replay == first


@pytest.mark.parametrize("flags", ["", "--randomly-dont-reorganize"])
@pytest.mark.parametrize(
    ("extra", "reason"),
    [
        (
            {"pytest_randomly.py": "raise AssertionError('shadow imported')"},
            "local module shadows worker plugin randomly",
        ),
        (
            {
                "extra-1.dist-info/METADATA": "Name: extra\nVersion: 1\n",
                "extra-1.dist-info/entry_points.txt": "[pytest11]\nrandomly = extra\n",
                "extra.py": "raise AssertionError('competing entry point loaded')",
            },
            "local entry point shadows worker plugin randomly",
        ),
        (
            {"conftest.py": 'pytest_plugins = ["extra"]', "extra.py": ""},
            "unknown pytest plugin extra",
        ),
        (
            {"pytest.ini": "[pytest]\naddopts = --randomly-dont-reset-seed\n"},
            "--randomly-dont-reset-seed",
        ),
    ],
)
def test_unsafe_runs_stay_serial_with_options_intact(tmp_path, flags, extra, reason):
    files = {
        **extra,
        "test_one.py": f"""
            from probe import record

            def test_one(request):
                record(request)
                assert request.config.option.randomly_seed == 0
                assert request.config.option.randomly_reorganize is {not flags}
                assert request.config.option.randomly_reset_seed is {"pytest.ini" not in extra}
        """,
    }
    result = run(
        tmp_path, "plugin", files, "--randomly-seed=0", *flags.split(), trace=True
    )
    result.check(0, ["test_one.py::test_one"])
    assert reason in result.output and "falling back" in result.output
    assert result.events[0].worker is None and "burst: gw" not in result.output


def test_conftest_only_registration_stays_serial(tmp_path):
    # Before pytest 9.2, pytest_plugins resolves modules, not entry points.
    name = "randomly" if pytest.version_tuple >= (9, 2) else "pytest_randomly"
    files = {
        "unit/conftest.py": f"pytest_plugins = [{name!r}]",
        "unit/test_one.py": """
            from probe import record

            def test_one(request):
                record(request)
                assert request.config.option.randomly_seed == -3
        """,
    }
    result = run(
        tmp_path,
        "plugin",
        files,
        "--disable-plugin-autoload",
        "-p",
        "burst",
        "--randomly-seed=-3",
        "unit",
    )
    result.check(0, ["unit/test_one.py::test_one"])
    assert "falling back" in result.output and result.events[0].worker is None
    if name == "randomly":
        assert "pytest-randomly needs -p randomly" in result.output
    else:
        assert "unknown pytest plugin pytest_randomly" in result.output


def test_worker_only_seeder_stays_serial_before_import(tmp_path):
    files = {
        "extra-1.dist-info/METADATA": "Name: extra\nVersion: 1\n",
        "extra-1.dist-info/entry_points.txt": (
            "[pytest_randomly.random_seeder]\nextra = extra:reseed\n"
        ),
        "extra.py": "raise AssertionError('worker-only seeder was imported')",
        "test_one.py": "from probe import record\ndef test_one(request): record(request)",
    }
    result = run(tmp_path, "plugin", files, "--noconftest", "--randomly-seed=4")
    result.check(0, ["test_one.py::test_one"])
    assert "custom pytest-randomly seeders" in result.output
    assert result.events[0].worker is None


def test_bad_selector_stops_shuffled_run_before_any_calls(tmp_path):
    files = {"test_a.py": SAMPLE, "test_b.py": SAMPLE}
    result = run(tmp_path, "native", files, "test_a.py", "test_b.py::test_missing")
    result.check(4, [])
    assert not result.events
    assert "test_missing" in result.output and "falling back" not in result.output


def test_zero_seed_and_failure_reach_both_workers(tmp_path):
    files = {
        "pytest.ini": "[pytest]\naddopts = --randomly-seed=0\n",
        "test_sample.py": """
            import pytest
            from probe import record

            @pytest.mark.parametrize("i", range(2))
            def test_sample(request, i):
                record(request)
                assert request.config.workerinput["randomly_seed"] == 0
                assert i == 1, "seeded failure"
        """,
    }
    result = run(tmp_path, "native", files, "--dist=loadgroup")
    result.check(1, [f"test_sample.py::test_sample[{i}]" for i in range(2)])
    result.check_workers()
    assert "seeded failure" in result.output and "1 failed, 1 passed" in result.output


def test_unknown_version_with_familiar_hooks_falls_back(tmp_path):
    info = "pytest_randomly-6.0.0.dist-info"
    files = {
        f"{info}/METADATA": "Name: pytest-randomly\nVersion: 6.0.0\n",
        f"{info}/entry_points.txt": "[pytest11]\nrandomly = pytest_randomly\n",
        "pytest_randomly/__init__.py": """
            def pytest_addoption(parser): pass
            def pytest_configure(config): pass
            def pytest_sessionstart(session): pass
            def pytest_report_header(config): pass
            def pytest_collection_modifyitems(items): pass
            def pytest_runtest_setup(item): pass
            def pytest_runtest_call(item): pass
            def pytest_runtest_teardown(item): pass
        """,
        "test_one.py": "from probe import record\ndef test_one(request): record(request)",
    }
    result = run(tmp_path, "native", files)
    result.check(0, ["test_one.py::test_one"])
    assert "unsupported pytest-randomly version 6.0.0" in result.output
    assert result.events[0].worker is None
