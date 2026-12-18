# Where workers spend time

## What the archive can answer

In the [attrs](../corpus_c3c51a4/data/attrs.json) and
[Click](../corpus_c3c51a4/data/click.json) runs, the two workers reached their
first calls less than 0.5 ms apart in every parallel invocation. Split each
invocation at its **earliest** call, then subtract xdist from Burst within
each round. Positive values mean Burst took longer in that interval.

| Pin | Round | Launch to first call (ms) | First call to exit (ms) | Total (ms) |
| --- | ---: | ---: | ---: | ---: |
| attrs | 1 | +65.0 | +379.8 | +444.8 |
| attrs | 2 | +87.9 | +148.6 | +236.4 |
| attrs | 3 | −85.6 | +134.6 | +49.0 |
| Click | 1 | −30.2 | −1,512.5 | −1,542.8 |
| Click | 2 | −137.1 | −1,348.9 | −1,486.0 |
| Click | 3 | −9.6 | −1,490.4 | −1,500.1 |

On attrs, the difference before the first call changed sign. The remaining
interval was longer for Burst in all three rounds. The first interval includes
initialization, collection and setup. The second includes reporting and
shutdown. The archive lacks worker finish times, individual
costs and collection spans. Burst's 1,043 / 379 calls and xdist's 695 / 727
cannot tell us who finished first. The archive also lacks the number of files
with selected items. With two workers, [the later reservation change](../../../src/coordinator/placement.rs)
can only affect three or four placement units, and only when pairing them
differently lowers the maximum assigned item count.
Both pins saw [thermal throttling](../corpus_c3c51a4/). These are descriptive
splits of the same three rounds, with no new corpus measurements or scores.

Recompute from the repository root. Rounding each column independently can
give a 0.1 ms difference in the sums.

```sh
python - <<'PY'
import json
from pathlib import Path

for pin in ("attrs", "click"):
    data = Path(f"benchmarks/studies/corpus_c3c51a4/data/{pin}.json")
    rounds = {}
    for row in json.loads(data.read_text())["samples"]:
        if row["mode"] != "parallel":
            continue
        calls = [w["first_call_ns"] for w in row["executors"].values()]
        first = min(calls)
        rounds[row["round"], row["engine"]] = first, row["exit_ns"] - first, row["exit_ns"]
        print(pin, row["round"], row["engine"], "spread (ms)", (max(calls) - first) / 1e6)
    for i in (1, 2, 3):
        pairs = zip(rounds[i, "burst"], rounds[i, "xdist"])
        print(pin, i, *(f"{(b - x) / 1e6:+.1f}" for b, x in pairs))
PY
```

## Inspect one synthetic run

Use a fresh [benchmark environment](../../README.md) with the pinned
requirements and a Burst wheel installed. Run one command at a time from
the repository root. Each makes one temporary eight-file suite with 16
cases per file, seed 42, two workers, plugin autoload disabled and a
30-second timeout. Use a new output file for every launch.

```sh
study=benchmarks/studies/worker_timeline
python -m pytest -q "$study"
out=$(mktemp -d)
python "$study/timeline.py" burst-pytest --shape imports --output "$out/full.json"
python "$study/timeline.py" burst-pytest --shape imports --dist worksteal --output "$out/stream.json"
python "$study/timeline.py" xdist --shape imports --dist worksteal --output "$out/xdist.json"
python "$study/timeline.py" burst-pytest --shape skew --output "$out/skew.json"
```

* `light` is the default [integer round trip](../../suites.py).
* `imports` requests 10 ms of sleep while importing each module. With
  `loadfile` (default) or xdist, each worker collects all 128 IDs. Burst
  worksteal can collect one file per assignment, including after execution
  starts. Inspect the collected IDs for repeated work.
* `skew` requests a 20 ms sleep in each of the 16 calls in one file.
  `loadfile` must keep that file together. Compare the workers' call time,
  protocol time and finish gap even when their item counts look similar.

## Check the two sources of delay

One local run of each command above gave these worker pairs (`gw0 / gw1`).
The workers made **64 calls each** in every example. Session start is
relative to launch. The last column is the gap between workers' final
observed events.

| Shape and mode | Session start (ms) | IDs collected | Collection (ms) | Protocols (ms) | Finish gap (ms) |
| --- | ---: | ---: | ---: | ---: | ---: |
| imports, Burst loadfile | 361.5 / 363.7 | 128 / 128 | 103.0 / 104.1 | 78.9 / 80.4 | 3.8 |
| imports, Burst worksteal | 351.3 / 354.6 | 64 / 64 | 49.4 / 52.6 | 70.8 / 72.2 | 5.4 |
| imports, xdist worksteal | 408.3 / 448.0 | 128 / 128 | 103.2 / 94.9 | 129.9 / 119.0 | 0.7 |
| skew, Burst loadfile | 340.8 / 338.3 | 128 / 128 | 26.5 / 29.9 | 407.8 / 80.4 | 325.3 |

On `imports`, Burst loadfile and xdist each collected every ID twice
across workers. Burst worksteal collected each ID once over four separate
collections per worker. On `skew`, `gw0` spent 323.6 ms inside the calls
from the delayed module alone. Similar session starts and identical counts
coexisted with a long finish gap.

These are checks of the observer on known delays. All processes shared
one logical CPU on a Linux laptop, with a cooldown between launches.
We used Python 3.12.14, pytest 9.2.0, xdist 3.9.0 and the cached Burst
wheel from `c3c51a4`, verified against the
[campaign SHA-256](../corpus_c3c51a4/data/campaign.json). A single run
under this affinity limit cannot rank engines or explain the archive.

## Read the timeline

The [adapter](probe.py) observes pluggy calls on workers inside the temporary
project environment. It keeps the four execution hooks of the ordinary probe.
The [driver](timeline.py) checks the generated IDs, passing reports on both
sides, process identities, call order and interval bounds before writing JSON.
Each event gives monotonic timestamps relative to launch in nanoseconds.
The file also includes the command and machine details. Review local paths
before sharing.

Each worker's row in `summary` accounts for the same elapsed time.

```text
exit_ns = session_ns + collection_ns + protocol_ns + gaps_ns
        + tail_gap_ns + after_workers_ns
```

* `session_ns` includes launch to `controller_session_ns`, then preflight,
  worker launch and initialization up to that worker's session start.
* `collection_ns` sums complete worker `pytest_collection` calls, including
  imports. `collected` counts IDs across these calls, including repetitions.
* `protocol_ns` spans setup, call, teardown and reporting inside each
  `pytest_runtest_protocol`. `call_ns` is the subset spent in
  `pytest_runtest_call`. Both measures include waits inside those hooks.
* `gaps_ns` covers time outside these hooks from session start to the last
  event. This can include dispatch, barriers, IPC and observer work.
  `tail_gap_ns` is the interval from this worker's last observed event
  to the latest across workers. A worker with no events uses session start.
  A large gap shows an early finish or lack of assignments. The worker may
  already be shutting down. The gap cannot establish CPU idleness or how
  much work could safely move.
* `after_workers_ns` covers the latest event through process exit and
  output drain. The controller and workers overlap. Adding worker durations
  together overstates elapsed time.

Hook monitoring, copying node IDs and writing profiles perturb the run.
Use this to diagnose the synthetic workloads only. Establish performance
separately with the ordinary benchmark harness.
