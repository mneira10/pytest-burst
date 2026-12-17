"""Run explicitly with the wheel and pinned benchmark dependencies installed."""

import json
import sys
from collections import Counter
from itertools import product
from pathlib import Path

ENGINES = ("serial", "xdist", "burst-pytest", "burst")
SCOPES = ("full", "focused")
EXTRA = 2


def test_cold_engines(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "benchmarks"))
    import bench

    # The harness permits a native engine without a Python controller. This
    # wheel launches one for both Burst commands. Require its trace before
    # cleanup. The harness checks the forwarded reports and worker calls.
    validate = bench.validate

    def require_controller(trace, *args):
        result = validate(trace, *args)
        assert any(
            path.read_text(encoding="utf-8").startswith("session\tmain\t0\n")
            for path in trace.iterdir()
        ), "missing pytest controller trace"
        return result

    output = tmp_path / "cold"
    args = [
        "bench.py",
        "--suites=light",
        "--state=cold",
        "--engines",
        *ENGINES,
        "--workers=2",
        "--repeats=1",
        f"--extra-tests={EXTRA}",
        f"--output={output}",
    ]
    monkeypatch.setattr(bench, "validate", require_controller)
    monkeypatch.setattr(sys, "argv", args)
    bench.main()

    # Both pytest plugins use identical flags and worker IDs.
    plugins = json.loads((output / "metadata.json").read_text())["plugins"]
    assert plugins["xdist"] == ["burst_bench_probe", "xdist.plugin"]
    assert plugins["burst-pytest"] == ["burst_bench_probe", "pytest_burst.plugin"]

    with (output / "raw.jsonl").open() as raw:
        rows = [json.loads(line) for line in raw]
    expected = Counter(product(["sample"], ENGINES, SCOPES, (0, EXTRA)))
    expected.update(product(["reference"], ["serial"], SCOPES, (0, EXTRA)))
    observed = Counter(
        (r["kind"], r["engine"], r["scope"], r["extra_tests"]) for r in rows
    )
    assert observed == expected
    for row in rows:
        assert row["suite"] == "light" and row["state"] == "cold"
        assert row["exit_status"] == 0
        focused = row["scope"] == "focused"
        assert row["passed"] == (1 if focused else 128 + row["extra_tests"])
        assert row["workers"] == ([] if row["engine"] == "serial" else ["gw0", "gw1"])

    summary = json.loads((output / "summary.json").read_text())
    assert Counter((s["engine"], s["scope"]) for s in summary) == Counter(
        product(ENGINES, SCOPES)
    )
    for group in summary:
        assert group["repetitions"] == 1
        assert set(group["by_extra_tests"]) == {"0", str(EXTRA)}
