"""Local synthetic selections only. No performance thresholds."""

import json
import sys
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import diagnose
import observe
import pytest

PASSED = [("setup", "passed"), ("call", "passed"), ("teardown", "passed")]
SKIPPED = [("setup", "skipped"), ("teardown", "passed")]
COMMAND = "python -m pytest -n auto"


def evidence(outcomes):
    project = {"command": COMMAND}
    reference = {
        "engine": "serial",
        "mode": "serial",
        "workers": 0,
        "active_executors": 1,
        "command": diagnose.measure.command(project, "serial"),
        "exit_status": 0,
        "plugins": [],
        "first_setup_ns": 1,
        "exit_ns": 5,
        "calls": sum(v == PASSED for v in outcomes.values()),
        "selection_sha256": observe.suite.digest(Counter(outcomes.keys())),
        "outcomes_sha256": observe.suite.digest(outcomes),
    }
    reference["executors"] = {"main": {"calls": reference["calls"], "first_call_ns": 2}}
    return {
        "collection": {
            "engine": "serial",
            "command": diagnose.measure.command(project, "serial", collect=True),
            "exit_status": 0,
            "plugins": [],
        },
        "selected": len(outcomes),
        "selection_sha256": reference["selection_sha256"],
        "outcomes_sha256": reference["outcomes_sha256"],
        "reference": reference,
    }


def request_for(outcomes, engine="burst", paths=False):
    args = SimpleNamespace(
        command=COMMAND, engine=engine, workers=2, timeout=30, paths=paths
    )
    return diagnose.request_for(args, evidence(outcomes))


@pytest.mark.parametrize("engine", ["burst", "xdist"])
def test_installed_engine(tmp_path, engine):
    pytest.importorskip("pytest_burst")
    pytest.importorskip("xdist")
    source = tmp_path / "project"
    source.mkdir()
    (source / "conftest.py").write_text('collect_ignore = ["ignored.py"]\n')
    (source / "pytest.ini").write_text("[pytest]\naddopts = -k chosen\n")
    outcomes = {}
    for i in range(5):
        module = f"test_{i}.py"
        skip = "import pytest\n@pytest.mark.skip\n" if i == 2 else ""
        (source / module).write_text(
            f"{skip}def test_chosen(): pass\ndef test_excluded(): assert False\n"
        )
        outcomes[f"{module}::test_chosen"] = SKIPPED if skip else PASSED
    request = request_for(outcomes, engine)
    result = observe.observe(tmp_path, source, request)
    assert result["automatic_loadfile"] == (engine == "burst")
    assert result["files"] == result["selected"] == 5
    assert result["calls"] == 4
    assert "test_" not in json.dumps(result)
    segments = [s for w in result["workers"].values() for s in w["segments"]]
    assert sorted(s["file"] for s in segments) == list(range(5))
    assert [s["file"] for s in segments if s["calls"] == 0] == [2]


@pytest.mark.parametrize(
    "third_cost,finish", [(4, (19, 24)), (9, (24, 24)), (14, (29, 24))]
)
def test_same_counts_allow_either_finish_order(third_cost, finish):
    # Two active files, two reservations. The only remaining file is
    # claimed when the first worker advances to its reserved file.
    selected = [715, 240, 200, 139, 138]
    calls = [705, 240, 200, 139, 138]
    costs = [10, 20, third_cost, 4, 5]
    assert sum(selected) == 1432 and selected == sorted(selected, reverse=True)
    lanes = [[0, 2], [1, 3]]
    lanes[costs[:2].index(min(costs[:2]))].append(4)

    def totals(values):
        return tuple(sum(values[i] for i in lane) for lane in lanes)

    assert totals(calls) == (1043, 379)
    assert totals(costs) == finish


@pytest.fixture
def traces(tmp_path):
    trace, profiles, plugins = (tmp_path / d for d in ("trace", "profiles", "plugins"))
    for path in (trace, profiles, plugins):
        path.mkdir()
    nodes = ["a::test[1::2]", "a::test[3]", "b::test", "c::test", "c::test2"]
    manifest = [[n, "/tmp/suite/" + n.partition("::")[0]] for n in nodes]
    outcomes = dict(zip(nodes, [PASSED, PASSED, SKIPPED, SKIPPED, SKIPPED]))
    request = request_for(outcomes)
    workers = [
        ("main", nodes, None, []),
        ("gw0", nodes[:3], 143, [(140, 150), (151, 160), (163, 170)]),
        ("gw1", nodes[3:], None, [(140, 145), (150, 185)]),
    ]
    for index, (worker, items, stamp, intervals) in enumerate(workers, start=10):
        remote = worker != "main"
        profile = {"worker": worker, "session_ns": 110 if remote else 105}
        records = [f"session\t{worker}\t{2 if remote else 0}"]
        if remote:
            records.append(f"first\t141\t{items[0]}")
            profile.update(
                collection_start=120,
                collection_end=130,
                manifest=manifest,
                protocols=[],
            )
        else:
            profile.update(requested="worksteal", dist="loadfile")
        for i, node in enumerate(items):
            phases = outcomes[node].copy()
            if remote:
                left, right = intervals[i]
                following = items[i + 1] if i + 1 < len(items) else None
                event = {
                    "node": node,
                    "following": following,
                    "start": left,
                    "end": right,
                }
                if phases == PASSED:
                    event.update(call_start=left + 2, call_end=right - 3)
                    phases.insert(1, ("execute", ""))
                profile["protocols"].append(event)
            for phase, outcome in phases:
                if phase == "execute":
                    records.append(f"execute\t{node}")
                else:
                    records.append(f"{phase}\t{outcome}\t{node}")
        records.append(
            "finish\t" + json.dumps([len(nodes), remote, nodes if remote else []])
        )
        pid = str(index)
        (trace / pid).write_text("\n".join(records) + "\n")
        (profiles / pid).write_text(json.dumps(profile))
        (plugins / worker).write_text(json.dumps([[], stamp]))

    def analyze():
        return observe.analyze(tmp_path, request, 100, 200, 0, diagnose.measure.SWITCH)

    return request, analyze


def test_protocols_calls_skips_and_finish_gaps(traces):
    request, analyze = traces
    report = analyze()
    assert "paths" not in report
    assert report["first_call_ns"] == 43
    assert report["after_first_call_ns"] == 57
    assert report["after_workers_ns"] == 15
    a, b = report["workers"].values()
    assert (a["items"], a["calls"], a["tail_gap_ns"]) == (3, 2, 15)
    assert (b["items"], b["calls"], b["tail_gap_ns"]) == (2, 0, 0)
    assert b["first_call_ns"] is None
    assert [s["file"] for s in a["segments"]] == [0, 1]
    assert [s["calls"] for s in a["segments"]] == [2, 0]
    assert [s["protocol_ns"] for s in a["segments"]] == [19, 7]
    assert [s["call_ns"] for s in a["segments"]] == [9, 0]
    assert b["protocol_ns"] == 40 and b["call_ns"] == 0
    for row in (a, b):
        parts = ("session_ns", "collection_ns", "protocol_ns", "gaps_ns", "tail_gap_ns")
        assert (
            sum(row[k] for k in parts) + report["after_workers_ns"] == report["exit_ns"]
        )
    request["paths"] = True
    assert analyze()["paths"] == ["/tmp/suite/a", "/tmp/suite/b", "/tmp/suite/c"]


@pytest.mark.parametrize(
    "change, reason",
    [
        (lambda p: p.update(worker="gw1"), "identity"),
        (lambda p: p.update(invalid=True), "unsupported"),
        (lambda p: p["manifest"].reverse(), "manifest"),
        (lambda p: p["protocols"].reverse(), "worker trace"),
        (lambda p: p["protocols"][1].update(following=None), "lookahead"),
        (lambda p: p["protocols"][1].update(start=149), "intervals"),
        (lambda p: p["protocols"][0].update(call_start=144), "intervals"),
        (lambda p: p["protocols"][1].pop("call_end"), "intervals"),
        (lambda p: p["protocols"][2].update(call_start=165), "skipped setup"),
        (lambda p: p["protocols"][2].update(end=201), "intervals"),
    ],
)
def test_invalid_profile(tmp_path, traces, change, reason):
    _, analyze = traces
    path = tmp_path / "profiles" / "11"
    data = json.loads(path.read_bytes())
    change(data)
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match=reason):
        analyze()


def test_serial_evidence_and_forwarded_reports_still_required(tmp_path, traces):
    request, analyze = traces
    for field in ("selection_sha256", "outcomes_sha256", "plugins"):
        reference = request["reference"]
        original = reference[field]
        reference[field] = "wrong"
        with pytest.raises(ValueError, match="serial"):
            analyze()
        reference[field] = original
    controller = tmp_path / "trace" / "10"
    controller.write_text(
        controller.read_text().replace("call\tpassed", "call\tskipped")
    )
    with pytest.raises(ValueError, match="controller reports"):
        analyze()


def test_actual_path_cannot_split_even_if_node_ids_disagree(tmp_path, traces):
    _, analyze = traces
    for pid in ("11", "12"):
        path = tmp_path / "profiles" / pid
        data = json.loads(path.read_bytes())
        data["manifest"][-1][1] = data["manifest"][2][1]
        path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="split"):
        analyze()


def test_reject_fallback_failures_and_unconfirmed_placement(tmp_path, traces):
    request, _ = traces
    for status, output in [(1, b""), (0, observe.suite.FALLBACK), (0, b"")]:
        with pytest.raises(ValueError, match="execution|loadfile"):
            observe.analyze(tmp_path, request, 100, 200, status, output)
    (tmp_path / "profiles" / "11").unlink()
    with pytest.raises(ValueError, match="missing"):
        observe.analyze(tmp_path, request, 100, 200, 0, diagnose.measure.SWITCH)


def test_explicit_offline_launch_and_private_report(tmp_path, monkeypatch, capsys):
    source, report = tmp_path / "reference", tmp_path / "private"
    source.write_text(json.dumps(evidence({"a": PASSED})))
    work = tmp_path / "work"
    (work / "project").mkdir(parents=True)
    (work / "env").mkdir()
    argv = [
        "diagnose.py",
        "burst",
        "--command",
        COMMAND,
        "--reference",
        str(source),
        "--work",
        str(work),
        "--output",
        str(report),
    ]
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setattr(diagnose.shutil, "which", lambda name: name)
    monkeypatch.setattr(diagnose.local, "restore_ignored_signals", lambda: None)
    launches = []

    def launch(args, log, limit):
        assert "--unshare-all" in args and "--share-net" not in args
        assert "--bind" not in args and "--clearenv" in args
        assert args[-1] == "/input/studies/placement_tail/observe.py"
        inputs = Path(args[args.index("/input") - 1])
        request = json.loads((inputs / "request.json").read_bytes())
        assert not request["paths"]
        assert request["command"] == COMMAND.split() + [
            "-p",
            "no:xdist",
            "-p",
            "no:xdist.looponfail",
        ]
        launches.append(request)
        return SimpleNamespace(
            returncode=0, stdout=b'{"diagnostic":"placement_tail","engine":"burst"}'
        )

    monkeypatch.setattr(diagnose.local, "launch_sandbox", launch)
    diagnose.main()
    assert report.stat().st_mode & 0o077 == 0
    assert capsys.readouterr().out == ""
    with pytest.raises(SystemExit):
        diagnose.main()
    argv[-1] = str(tmp_path / "other")
    argv[3] += " -k altered"
    with pytest.raises(SystemExit):
        diagnose.main()
    assert len(launches) == 1
    assert not (tmp_path / "other").exists()
