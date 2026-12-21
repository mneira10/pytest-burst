"""Reconcile one hosted run. Never render raw project text in Actions Markdown."""

import hashlib
import json
import math
import os
import re
import sys
from collections import Counter
from pathlib import Path
from statistics import median

from scenarios import CASES, ROUNDS, local, suite, workloads

score = local.score
MANIFEST = hashlib.sha256(local.MANIFEST.read_bytes()).hexdigest()


def metrics(rows):
    wall = [r["exit_ns"] for r in rows]
    first = [min(w["first_call_ns"] for w in r["executors"].values()) for r in rows]
    if any(type(t) is not int or not 0 < t <= 630_000_000_000 for t in wall + first):
        raise ValueError("invalid timing")
    center = median(wall)
    return {
        "wall_ms": center / 1e6,
        "mad_ms": median(abs(x - center) for x in wall) / 1e6,
        "first_ms": median(first) / 1e6,
        "active": len(rows[0]["executors"]),
        "workers": rows[0]["workers"],
    }


def summarize(result, engines, status, environment):
    samples = result["samples"]
    if type(result["selected"]) is not int or not 0 < result["selected"] < 10**8:
        raise ValueError("invalid selection")
    data = {
        "status": status,
        "selected": result["selected"],
        "engines": {
            e: metrics([r for r in samples if r["engine"] == e]) for e in engines
        },
        "profile": suite.digest(
            [
                MANIFEST,
                ROUNDS,
                result["selection_sha256"],
                result["outcomes_sha256"],
                environment,
            ]
        ),
    }
    if "burst" in engines:
        by_round = {(r["round"], r["engine"]): r["exit_ns"] for r in samples}
        data["wins"] = sum(
            by_round[i, "burst"] < by_round[i, "xdist"] for i in range(1, ROUNDS + 1)
        )
        data["ratio"] = (
            data["engines"]["burst"]["wall_ms"] / data["engines"]["xdist"]["wall_ms"]
        )
    return data


def generated(case, records):
    engines = CASES[case]
    result = records["cases"][case]
    expected = Counter((i, e) for i in range(1, ROUNDS + 1) for e in engines)
    if Counter((r["round"], r["engine"]) for r in result["samples"]) != expected:
        raise ValueError("missing or duplicate sample")
    if Counter(r["engine"] for r in result["primes"]) != Counter(
        engines if case == "repeat" else ()
    ):
        raise ValueError("wrong prime count")
    for row in result["primes"] + result["samples"]:
        workers = {"serial": 0, "burst-cap": 1}.get(row["engine"], 2)
        active = 1 if case == "one-file" or not workers else workers
        executors = row["executors"]
        if (
            row["workers"] != workers
            or len(executors) != active
            or not set(executors)
            <= ({f"gw{i}" for i in range(workers)} if workers else {"main"})
            or any(
                w["calls"] <= 0 or not 0 < w["first_call_ns"] <= row["exit_ns"]
                for w in executors.values()
            )
            or sum(w["calls"] for w in executors.values()) != row["calls"]
            or row["calls"] != result["selected"]
        ):
            raise ValueError("invalid worker participation")
    machine = records["machine"]
    return summarize(
        result, engines, "diagnostic", [machine["python"], machine["packages"]]
    )


def project(path, name, wheel):
    result = json.loads((path / f"{name}.json").read_bytes())
    campaign = json.loads((path / "campaign.json").read_bytes())
    if (
        campaign["manifest"],
        campaign["wheel"],
        campaign["repeats"],
        campaign["timeout"],
        campaign["cooldown"],
    ) != (MANIFEST, wheel, ROUNDS, 600, 0):
        raise ValueError("different measurement inputs")
    status, engines = score.summarize(local.PROJECTS[name], campaign, result)
    if status in ("incomplete", "unsupported"):
        # Never echo the untrusted exception, even when pytest itself fails.
        stage = re.match(
            r"(fetch|build|measure|collection|reference|round [1-7] (?:serial|xdist|burst))\b",
            result.get("error", ""),
        )
        return {"status": status, "stage": stage[1] if stage else "validation"}
    if (
        name == "dateutil"
        and campaign.get("dateutil_tzdata_sha256") != local.DATEUTIL_TZDATA
    ):
        raise ValueError("wrong dateutil time zone database")
    environment = [
        campaign["python"],
        campaign["sandbox_timezone_sha256"],
        campaign.get("dateutil_tzdata_sha256"),
        result["packages"],
    ]
    return summarize(result, engines, status, environment)


def collect(root, scope, wheel):
    requested = workloads(scope)
    data = {}
    # download-artifact flattens a single matching archive into the target
    # directory, even with a pattern. This also happens on partial failures.
    for name in [*CASES, *local.PROJECTS]:
        if name not in CASES and name not in requested:
            data[name] = {"status": "missing"}
            continue
        try:
            workload = "synthetic" if name in CASES else name
            directory = root / f"records-{workload}"
            if not directory.exists():
                directory = root
            if name in CASES:
                source = directory / "synthetic.json"
                records = json.loads(source.read_bytes())
                if records["wheel"] != wheel:
                    raise ValueError("wheel mismatch")
                data[name] = generated(name, records)
            else:
                data[name] = project(directory, name, wheel)
        except (
            OSError,
            ValueError,
            KeyError,
            IndexError,
            AttributeError,
            TypeError,
            ArithmeticError,
        ):
            # Every requested job must supply complete evidence, even if a
            # different matrix leg failed. Do not print untrusted exceptions.
            data[name] = {"status": "incomplete", "stage": "evidence"}
    return data


def history(directory):
    runs = []
    for path in directory.glob("*/summary.json"):
        if not path.parent.name.isdecimal():
            continue
        try:
            previous = json.loads(path.read_bytes())
            if previous.get("schema") == 1 and isinstance(
                previous.get("results"), dict
            ):
                runs.append((int(path.parent.name), previous["results"]))
        except (OSError, ValueError, AttributeError):
            continue
    return sorted(runs, reverse=True)[:5]


def ratios(name, item, runs):
    for run, data in runs:
        record = data.get(name)
        if isinstance(record, dict) and record.get("profile") == item["profile"]:
            ratio = record.get("ratio")
            if type(ratio) in (float, int) and 0 < ratio < 1e9 and math.isfinite(ratio):
                yield run, ratio


def render(data, runs):
    print("# Burst performance\n")
    print(
        f"{ROUNDS} rounds per engine. Each workload runs on one VM. Times in ms. "
        "Wall spread is median absolute deviation. Lower is better.\n"
    )
    counts = Counter(data[n]["status"] for n in local.PROJECTS)
    print("### Pinned projects\n")
    print(
        " · ".join(f"**{k}** {counts[k]}/{len(local.PROJECTS)}" for k in score.STATUSES)
    )
    print(
        "\nOnly validated multi-worker results count toward 18/20. Synthetic cases are separate.\n"
    )
    print("### Median wall time\n")
    print(
        "| Workload | Result | IDs | Serial | xdist | Burst | vs xdist | Rounds won |"
    )
    print("|:--|:--|--:|--:|--:|--:|--:|--:|")
    for name in [*local.PROJECTS, *CASES]:
        item = data[name]
        if item["status"] == "missing":
            continue
        engines = item.get("engines", {})
        walls = []
        for engine in score.ENGINES:
            stat = engines.get(engine)
            walls.append(
                f"{stat['wall_ms']:.1f} ± {stat['mad_ms']:.1f}" if stat else "—"
            )
        change = f"{item['ratio'] - 1:+.1%}" if "ratio" in item else "—"
        wins = f"{item['wins']}/{ROUNDS}" if "wins" in item else "—"
        status = item["status"]
        if "stage" in item:
            status += f" ({item['stage']})"
        print(
            f"| {name} | {status} | {item.get('selected', '—')} | {' | '.join(walls)} | {change} | {wins} |"
        )
    print("\n### Burst controls\n")
    for name, variant, label in [
        ("repeat", "burst-off", "Repeat with history disabled"),
        ("one-file", "burst-cap", "One file with the opt-in cap"),
    ]:
        stats = data[name].get("engines", {})
        if variant in stats:
            a, b = stats["burst"], stats[variant]
            print(
                f"- {label} changes median wall from {a['wall_ms']:.1f} to {b['wall_ms']:.1f} ms "
                f"and active/started workers from {a['active']}/{a['workers']} to {b['active']}/{b['workers']}."
            )
    print("\n### Median first call and workers with calls / started\n")
    print("| Workload | Serial | xdist | Burst |")
    print("|:--|--:|--:|--:|")
    for name, item in data.items():
        stats = item.get("engines", {})
        if stats:
            values = []
            for engine in score.ENGINES:
                if engine not in stats:
                    values.append("—")
                    continue
                s = stats[engine]
                workers = f" ({s['active']}/{s['workers']})" if s["workers"] else ""
                values.append(f"{s['first_ms']:.1f}{workers}")
            print(f"| {name} | {' | '.join(values)} |")
    print("\n### Recent main comparisons\n")
    print(
        "Burst wall / xdist wall. Prior runs newest first. A rise of at least 10% against the latest match flags a possible regression. Shared runners add noise.\n"
    )
    print("| Workload | Current | Previous ratios | Change |")
    print("|:--|--:|:--|--:|")
    for name, item in data.items():
        if "ratio" not in item:
            continue
        current = item["ratio"]
        prior = list(ratios(name, item, runs))
        links = " · ".join(
            f"[{ratio:.2f}×](https://github.com/mneira10/pytest-burst/actions/runs/{run})"
            for run, ratio in prior
        )
        change = "—"
        if prior:
            delta = current / prior[0][1] - 1
            change = ("⚠ " if delta >= 0.10 else "") + f"{delta:+.1%}"
        print(f"| {name} | {current:.2f}× | {links or 'No matching run'} | {change} |")


def main(scope, wheel):
    data = collect(Path("raw"), scope, wheel)
    render(data, history(Path("history")))
    suite.bench.write_json(
        Path("summary.json"),
        {
            "schema": 1,
            "sha": os.environ.get("GITHUB_SHA"),
            "wheel": wheel,
            "scope": scope,
            "manifest": MANIFEST,
            "rounds": ROUNDS,
            "results": data,
        },
    )
    return int(
        any(item["status"] in ("incomplete", "unsupported") for item in data.values())
    )


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
