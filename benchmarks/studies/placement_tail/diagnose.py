"""Profile one prepared pytest selection in an offline sandbox. Never score it."""

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
BENCH = HERE.parents[1]
sys.path.insert(0, str(BENCH / "corpus"))
import local
import measure
import score


def request_for(args, baseline):
    # Execute only the operator's command. No commands come from saved JSON.
    project = {"command": args.command}
    command = shlex.split(args.command)
    collection = baseline["collection"]
    reference = baseline["reference"]
    if (
        (command[:1] != ["pytest"] and command[:3] != ["python", "-m", "pytest"])
        or args.workers < 2
        or collection["engine"] != "serial"
        or collection["exit_status"] != 0
        or collection["command"] != measure.command(project, "serial", collect=True)
        or reference["engine"] != "serial"
        or not re.fullmatch("[0-9a-f]{64}", reference["selection_sha256"])
        or not re.fullmatch("[0-9a-f]{64}", reference["outcomes_sha256"])
        or not score.valid_row(reference, project, baseline)
    ):
        raise ValueError("expected matching successful serial collection and execution")
    return {
        "engine": args.engine,
        "workers": args.workers,
        "timeout": args.timeout,
        "command": measure.command(project, args.engine),
        "selected": baseline["selected"],
        "reference": reference,
        "paths": args.paths,
    }


def launch(work, request):
    if not shutil.which("uv") or not shutil.which("bwrap"):
        raise ValueError("uv and Bubblewrap required")
    if {p.name for p in work.iterdir()} != {"env", "project"}:
        raise ValueError("provide only the prepared environment and project")
    with tempfile.TemporaryDirectory() as tmp:
        inputs = Path(tmp)
        for name in (
            *local.INPUTS,
            "studies/placement_tail/probe.py",
            "studies/placement_tail/observe.py",
        ):
            (inputs / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(BENCH / name, inputs / name)
        (inputs / "request.json").write_text(json.dumps(request), encoding="utf-8")
        local.restore_ignored_signals()
        args = local.sandbox(inputs, work.resolve(), "measure")
        args += [
            "/work/env/bin/python",
            "-I",
            "/input/studies/placement_tail/observe.py",
        ]
        proc = local.launch_sandbox(args, subprocess.DEVNULL, request["timeout"] + 30)
        if proc.returncode:
            raise ValueError("sandbox or validation failed")
        return json.loads(proc.stdout)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("engine", choices=["burst", "xdist"])
    parser.add_argument(
        "--work", type=Path, required=True, help="prepared project/ and env/"
    )
    parser.add_argument(
        "--command", required=True, help="original parallel pytest command"
    )
    parser.add_argument(
        "--reference", type=Path, required=True, help="serial evidence JSON"
    )
    parser.add_argument("--workers", type=measure.suite.bench.positive, default=2)
    parser.add_argument("--timeout", type=measure.suite.bench.positive, default=90)
    parser.add_argument("--output", type=Path, required=True, help="new private report")
    parser.add_argument(
        "--paths", action="store_true", help="include sandbox file paths"
    )
    args = parser.parse_args()
    if args.output.exists():
        parser.error("choose a new output file")
    stage = "matching the serial reference"
    try:
        request = request_for(args, json.loads(args.reference.read_bytes()))
        stage = "running or validating the offline invocation"
        report = launch(args.work, request)
        if report["diagnostic"] != "placement_tail" or report["engine"] != args.engine:
            raise ValueError("invalid diagnostic")
        stage = "writing the local report"
        fd = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(report, stream, indent=2)
            stream.write("\n")
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
        # Neither untrusted pytest output nor file paths belong on the terminal.
        parser.exit(1, f"diagnostic aborted while {stage}\n")


if __name__ == "__main__":
    main()
