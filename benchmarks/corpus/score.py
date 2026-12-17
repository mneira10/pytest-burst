"""Account for every pinned project, even in partial campaigns."""

import json
import re
from collections import Counter
from statistics import median

from measure import ENGINES, command

STATUSES = ("faster", "slower/tied", "fallback", "unsupported", "incomplete", "missing")


def valid_row(row, project, result):
    engine = row["engine"]
    fallback = "fallback" in row
    parallel = engine != "serial" and not fallback
    count = project.get("workers", 2) if parallel else 0
    executors = row["executors"]
    return (
        (not fallback or engine == "burst")
        and (not parallel or count >= 2)
        and row["mode"]
        == ("fallback" if fallback else "parallel" if parallel else "serial")
        and row["command"] == command(project, engine)
        and row["exit_status"] == 0
        and row["workers"] == count
        and row["active_executors"] == (count or 1)
        and set(executors) == ({f"gw{i}" for i in range(count)} if count else {"main"})
        and all(
            worker["calls"] > 0
            and 0 < row["first_setup_ns"] <= worker["first_call_ns"] <= row["exit_ns"]
            for worker in executors.values()
        )
        and sum(w["calls"] for w in executors.values()) == row["calls"]
        and 0 < row["calls"] == result["reference"]["calls"] <= result["selected"]
        and row["plugins"] == result["collection"]["plugins"]
        and row["selection_sha256"] == result["selection_sha256"]
        and row["outcomes_sha256"] == result["outcomes_sha256"]
    )


def summarize(project, campaign, result):
    if result["campaign"] != campaign or result["revision"] != project["revision"]:
        return "incomplete", {}
    if "error" in result:
        failed = [
            result.get("collection", {}),
            result.get("reference", {}),
            *result.get("samples", []),
        ]
        if any(row.get("exit_status") == 4 for row in failed):
            return "unsupported", {}
        return "incomplete", {}

    rows = result["samples"]
    repeats = campaign["repeats"]
    expected = Counter((i, e) for i in range(1, repeats + 1) for e in ENGINES)
    if (
        repeats < 1
        or Counter((r["round"], r["engine"]) for r in rows) != expected
        or result["collection"]["command"] != command(project, "serial", collect=True)
        or result["collection"]["exit_status"] != 0
        or result["reference"]["engine"] != "serial"
        or not all(
            re.fullmatch("[0-9a-f]{64}", result[k])
            for k in ("selection_sha256", "outcomes_sha256")
        )
        or not all(valid_row(r, project, result) for r in [result["reference"], *rows])
    ):
        return "incomplete", {}
    summary = {}
    for engine in ENGINES:
        samples = [r for r in rows if r["engine"] == engine]
        if any("fallback" in r for r in samples):
            return "fallback", summary
        summary[engine] = {
            "first_call_ns": median(
                min(w["first_call_ns"] for w in r["executors"].values())
                for r in samples
            ),
            "exit_ns": median(r["exit_ns"] for r in samples),
            "workers": samples[0]["workers"],
        }
    if repeats < 3:
        return "incomplete", summary
    faster = summary["burst"]["exit_ns"] < summary["xdist"]["exit_ns"]
    return "faster" if faster else "slower/tied", summary


def show(projects, manifest, results):
    counts = Counter()
    print("Median first call / wall (ms), workers with calls in parentheses")
    print(
        f"{'project':<14} {'status':<12} {'matched':>8}"
        + "".join(f"{e:>22}" for e in ENGINES)
    )
    try:
        campaign = json.loads((results / "campaign.json").read_text())
    except (OSError, ValueError):
        campaign = {}
    for name, project in projects.items():
        path = results / f"{name}.json"
        matched = "-"
        status, summary = "missing", {}
        if path.exists():
            status = "incomplete"
            try:
                if campaign["manifest"] == manifest and re.fullmatch(
                    "[0-9a-f]{64}", campaign["wheel"]
                ):
                    result = json.loads(path.read_text())
                    status, summary = summarize(project, campaign, result)
                    if summary:
                        matched = str(result["selected"])
            except (
                OSError,
                ValueError,
                KeyError,
                TypeError,
                AttributeError,
                IndexError,
            ):
                pass  # Partial or malformed data cannot reduce the denominator.
        elif path.with_suffix(".log").exists():
            status = "incomplete"
        counts[status] += 1
        values = []
        for engine in ENGINES:
            if engine in summary:
                stats = summary[engine]
                value = f"{stats['first_call_ns'] / 1e6:.1f}/{stats['exit_ns'] / 1e6:.1f} ({stats['workers']})"
            else:
                value = "-"
            values.append(f"{value:>22}")
        print(f"{name:<14} {status:<12} {matched:>8}" + "".join(values))
    total = len(projects)
    print("  ".join(f"{k} {counts[k]}/{total}" for k in STATUSES))
    print(
        f"Observed faster with parity: {counts['faster'] / total:.1%} (goal 90%, shared load and small samples are inconclusive)"
    )
    return counts
