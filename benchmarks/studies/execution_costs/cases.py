"""One generated loadfile selection, using the existing execution validators."""

import argparse
import json
import os
import sys
import tempfile
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "placement_tail"))
import observe

COMMAND = {"command": "python -m pytest -n auto --dist=loadfile"}
SHAPES = {
    "few": [64, 24, 18, 12, 10],
    "skew": [32] * 4,
    "last": [32] * 4,
    "light": [16] * 8,
    "small": [4] * 32,
    "three": [45, 30, 25],
    "four": [45, 30, 25, 5],
    "five": [10, 9, 8, 4, 4],
    "mixed": [9, 7, 7, 7],
    "two": [64, 64],
    "single": [128],
}


def generate(project, shape):
    project.mkdir()
    (project / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    outcomes = {}
    for file, count in enumerate(SHAPES[shape]):
        name = f"test_{file:04}.py"
        delay = ""
        if shape in {"few", "three", "four", "five", "mixed"}:
            delay = "    time.sleep(0.002)\n"
        elif shape == "skew":
            delay = f"    time.sleep({0.006 if file == 0 else 0.001})\n"
        elif shape == "last" and file == 0:
            delay = "    if value == 31:\n        time.sleep(0.1)\n"
        (project / name).write_text(
            "import time\nimport pytest\n\n"
            f'@pytest.mark.parametrize("value", range({count}))\n'
            "def test_roundtrip(value):\n"
            f"{delay}    assert int(str(value)) == value\n",
            encoding="utf-8",
        )
        for value in range(count):
            outcomes[f"{name}::test_roundtrip[{value}]"] = [
                (phase, "passed") for phase in ("setup", "call", "teardown")
            ]
    return outcomes


def run(root, shape, profile):
    project = root / "project"
    outcomes = generate(project, shape)
    selected = Counter(outcomes.keys())
    if profile:
        # Use generated expectations in place of a corpus archive.
        request = dict(
            engine="burst",
            command=observe.measure.command(COMMAND, "burst"),
            workers=2,
            paths=False,
            timeout=20,
            selected=len(selected),
            reference=dict(
                plugins=[],
                calls=len(outcomes),
                selection_sha256=observe.suite.digest(selected),
                outcomes_sha256=observe.suite.digest(outcomes),
            ),
        )
        return observe.observe(root, project, request)

    # measure.invoke stages a fresh suite in the parent of its temp directory.
    # Keep both directories inside this invocation's private root.
    row = {"engine": "burst"}
    cwd, temp = Path.cwd(), tempfile.tempdir
    try:
        os.chdir(project)
        tempfile.tempdir = str(root)
        observe.measure.invoke(COMMAND, row, 20, selected, outcomes)
    finally:
        os.chdir(cwd)
        tempfile.tempdir = temp
    if (
        row["mode"] != "parallel"
        or row["plugins"]
        or row["workers"] != 2
        or len(row["executors"]) != min(2, len(SHAPES[shape]))
    ):
        raise ValueError("unexpected workers, fallback or extra plugins")
    first = min(w["first_call_ns"] for w in row["executors"].values())
    return dict(row, first_call_ns=first, after_first_call_ns=row["exit_ns"] - first)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("shape", choices=SHAPES)
    parser.add_argument("--profile", action="store_true")
    args = parser.parse_args()
    if args.profile and args.shape == "single":
        parser.error("placement_tail requires work on both workers")
    with tempfile.TemporaryDirectory() as directory:
        row = run(Path(directory).resolve(), args.shape, args.profile)
        print(json.dumps(dict(shape=args.shape, **row)))
