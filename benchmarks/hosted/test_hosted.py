"""Exercise the Actions boundary with generated records and saved local evidence."""

import json
from collections import Counter
from pathlib import Path

import dashboard
import pytest
import scenarios

WHEEL = "a" * 64


def test_manual_scopes():
    assert scenarios.workloads("synthetic") == ["synthetic"]
    assert scenarios.workloads("pilot") == [
        "synthetic",
        "click",
        "attrs",
        "dateutil",
        "build",
    ]
    assert len(scenarios.workloads("all")) == 21
    with pytest.raises(KeyError):
        scenarios.workloads("untrusted input")


@pytest.mark.parametrize("case", scenarios.CASES)
def test_rotates_and_primes_only_repeated_work(monkeypatch, tmp_path, case):
    ids = Counter(["test.py::test_body"])
    calls = []

    def generate(name, path):
        path.mkdir()
        return [], scenarios.suite.digest(ids)

    def launch(cwd, paths, variant, expected=None, reference=None):
        if reference is not None:
            cache = cwd / "cache"
            calls.append((variant, cache.exists()))
            cache.touch()
        return ids, {"engine": variant}

    monkeypatch.setattr(scenarios, "generate", generate)
    monkeypatch.setattr(scenarios, "launch", launch)
    result = scenarios.sample(case, tmp_path, scenarios.ROUNDS)
    engines = list(scenarios.CASES[case])
    rounds = result["samples"]
    assert len(rounds) == 7 * len(engines)
    for i in range(7):
        offset = i % len(engines)
        assert [r["engine"] for r in rounds if r["round"] == i + 1] == (
            engines[offset:] + engines[:offset]
        )
    primes = len(engines) if case == "repeat" else 0
    assert len(result["primes"]) == primes
    assert [warm for _, warm in calls] == [False] * primes + [bool(primes)] * len(
        rounds
    )


def example(case):
    def row(engine, i):
        workers = {"serial": 0, "burst-cap": 1}.get(engine, 2)
        active = 1 if not workers or case == "one-file" else 2
        return {
            "engine": engine,
            "round": i,
            "workers": workers,
            "executors": {
                (f"gw{n}" if workers else "main"): {
                    "first_call_ns": 10,
                    "calls": 2 // active,
                }
                for n in range(active)
            },
            "calls": 2,
            "exit_ns": 1_000_000 * (i + (20 if engine == "burst" else 10)),
        }

    engines = scenarios.CASES[case]
    return {
        "selection_sha256": "d" * 64,
        "outcomes_sha256": "e" * 64,
        "selected": 2,
        "primes": [row(e, 0) for e in engines] if case == "repeat" else [],
        "samples": [row(e, i) for i in range(1, 8) for e in engines],
    }


@pytest.fixture
def records(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    raw = tmp_path / "raw"
    raw.mkdir()
    return raw, {
        "wheel": WHEEL,
        "machine": {"python": "3.12.14", "packages": {}},
        "cases": {case: example(case) for case in scenarios.CASES},
    }


@pytest.mark.parametrize("flat", [True, False])
def test_artifact_layout_history_and_slow_timing_are_advisory(records, flat, capsys):
    root, raw = records
    path = root if flat else root / "records-synthetic"
    path.mkdir(exist_ok=True)
    (path / "synthetic.json").write_text(json.dumps(raw))
    assert dashboard.main("synthetic", WHEEL) == 0
    data = json.loads(Path("summary.json").read_text())
    light = data["results"]["light"]
    assert light["ratio"] == 24 / 14 and light["wins"] == 0
    assert light["engines"]["burst"]["mad_ms"] == 2
    assert data["results"]["one-file"]["engines"]["burst-cap"]["workers"] == 1
    assert data["results"]["click"]["status"] == "missing"
    for run, value in [(1, 1), (2, "::error::untrusted"), (3, 3)]:
        folder = Path("history") / str(run)
        folder.mkdir(parents=True)
        light["ratio"] = value
        if run == 3:
            light["profile"] = "changed"
        (folder / "summary.json").write_text(json.dumps(data))
    assert dashboard.main("synthetic", WHEEL) == 0
    out = capsys.readouterr().out
    assert "⚠ +71.4%" in out and "/runs/1)" in out
    trend = next(line for line in out.splitlines() if "⚠ +71.4%" in line)
    assert (
        "untrusted" not in out and "/runs/3)" not in trend and "/runs/2)" not in trend
    )


@pytest.mark.parametrize(
    "bad", ["wheel", "count", "worker", "prime", "duplicate", "stamp"]
)
def test_corrupt_record_fails_and_retains_other_cases(records, bad):
    root, raw = records
    case = raw["cases"]["repeat"]
    row = case["samples"][-1]
    if bad == "wheel":
        raw["wheel"] = "f" * 64
    elif bad == "count":
        row["calls"] = 3
    elif bad == "worker":
        row["executors"].pop("gw0")
    elif bad == "prime":
        case["primes"].clear()
    elif bad == "duplicate":
        case["samples"].append(row)
    else:
        row["executors"]["gw0"]["first_call_ns"] = row["exit_ns"] + 1
    (root / "synthetic.json").write_text(json.dumps(raw))
    assert dashboard.main("synthetic", WHEEL) == 1
    data = json.loads(Path("summary.json").read_text())["results"]
    assert data["repeat"]["status"] == "incomplete"
    if bad != "wheel":
        assert data["skew"]["status"] == "diagnostic"


def test_real_score_denominator_and_rejection_of_drift(records, monkeypatch, capsys):
    root, _ = records
    # Exercise the production scorer on reviewed three-round fixtures.
    monkeypatch.setattr(dashboard, "ROUNDS", 3)
    archive = scenarios.ROOT / "studies" / "corpus_ee17ca8" / "data"
    for name in ("click", "dateutil"):
        path = root / f"records-{name}"
        path.mkdir()
        result = json.loads((archive / f"{name}.json").read_text())
        result["campaign"].update(wheel=WHEEL, cooldown=0)
        if name == "dateutil":
            result["campaign"]["dateutil_tzdata_sha256"] = (
                scenarios.local.DATEUTIL_TZDATA
            )
        (path / "campaign.json").write_text(json.dumps(result["campaign"]))
        (path / f"{name}.json").write_text(json.dumps(result))
    data = dashboard.collect(root, "pilot", WHEEL)
    assert data["click"]["status"] == "faster"
    assert data["dateutil"]["status"] == "fallback"
    assert "burst" not in data["dateutil"]["engines"]
    assert "ratio" not in data["dateutil"]
    assert data["attrs"]["status"] == "incomplete"
    dashboard.render(data, [])
    assert "**missing** 16/20" in capsys.readouterr().out
    assert dashboard.collect(root, "pilot", "f" * 64)["click"]["status"] == "incomplete"
    result["samples"][0]["outcomes_sha256"] = "b" * 64
    (path / "dateutil.json").write_text(json.dumps(result))
    assert dashboard.collect(root, "pilot", WHEEL)["dateutil"]["status"] == "incomplete"


def test_failure_evidence_is_bounded_and_omits_untrusted_values(tmp_path):
    from failures import identifiers

    log = tmp_path / "pin.log"
    log.write_bytes(
        b"FAILED earlier.py::test_outside_tail\n"
        + b"!" * 8000
        + b"\n::error::invalid\nFAILED tests/test_a.py::Class::test_failure[private] - private\n"
        + b"FAILED tests/test_a.py::Class::test_failure[other]\n"
        + b"FAILED tests/invalid.py::\x1b[1mattack\n"
        + b"ERROR tests/test_setup.py::test_error\n"
        + b"".join(f"FAILED test.py::test_{i}\n".encode() for i in range(32))
    )
    assert identifiers(log) == [
        "test_a.py::Class::test_failure",
        "test_setup.py::test_error",
    ] + [f"test.py::test_{i}" for i in range(10)]


def test_failure_stage_does_not_publish_untrusted_error(tmp_path):
    campaign = {
        "manifest": dashboard.MANIFEST,
        "wheel": WHEEL,
        "repeats": 7,
        "timeout": 600,
        "cooldown": 0,
    }
    result = {
        "error": "reference: ::error::hidden",
        "campaign": campaign,
        "revision": scenarios.local.PROJECTS["click"]["revision"],
    }
    (tmp_path / "campaign.json").write_text(json.dumps(campaign))
    (tmp_path / "click.json").write_text(json.dumps(result))
    assert dashboard.project(tmp_path, "click", WHEEL) == {
        "stage": "reference",
        "status": "incomplete",
    }
