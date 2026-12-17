"""Compare two installed native launchers with fresh, two-worker projects."""

import os
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

CASES = [
    ("slow", 0.012, 0, False),
    ("slow + tiny", 0.012, 0, True),
    ("slow import + tiny", 0, 0.350, True),
    ("cheap", 0, 0, False),
]


def measure(binary, delay, pause, extra):
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        (root / "test_work.py").write_text(f"""
import os
import time
from pathlib import Path
import pytest

worker = os.environ["PYTEST_XDIST_WORKER"]
Path("import-" + worker).touch()
if {pause}:
    time.sleep({pause})

@pytest.mark.parametrize("i", range(96))
def test_work(i):
    with open("calls-" + worker, "a") as log:
        print(i, file=log)
    if {delay}:
        time.sleep({delay})
""")
        if extra:
            (root / "test_tiny.py").write_text("def test_tiny(): pass")
        env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
        env.pop("PYTHONPATH", None)
        env.update(PYTEST_BURST_HISTORY="0", PYTEST_BURST_TRACE="1")
        start = time.perf_counter()
        result = subprocess.run(
            [binary, "-n", "2", "-q"],
            cwd=root,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        elapsed = time.perf_counter() - start
        assert result.returncode == 0 and f"{96 + extra} passed" in result.stdout, result
        calls = list(root.glob("calls-*"))
        assert sorted(int(i) for log in calls for i in log.read_text().split()) == list(
            range(96)
        )
        imports = len(list(root.glob("import-*")))
        assert imports == len(calls) == 1 + result.stderr.count("released "), result
        return elapsed, imports


def main(before, after):
    engines = [("before", Path(before).resolve()), ("after", Path(after).resolve())]
    for name, *args in CASES:
        samples = {key: [] for key, _ in engines}
        for iteration in range(5):
            for key, binary in engines if iteration % 2 == 0 else reversed(engines):
                samples[key].append(measure(binary, *args))
        for key, runs in samples.items():
            seconds, imports = zip(*runs)
            print(name, key, [round(s, 4) for s in seconds], "imports", imports,
                  "median", round(statistics.median(seconds), 4), flush=True)


if __name__ == "__main__":
    main(*sys.argv[1:])
