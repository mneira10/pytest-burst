# Can a Burst worker reuse Python across runs?

**Keep fresh processes as the default.** Preloading Python, pytest and the
Burst worker in a Linux parent saved about 107 ms to first body on repeat
requests here. Running another pytest session in the same interpreter returned
false passes after edits. Forking fresh children fixed those cases, but even a
fresh child inherited stale code when the parent had already imported it.

This is a **single-worker experiment** on generated projects. Burst already
keeps workers alive across assignments within a run. This study tests reuse
*between* runs. It leaves the runner, fallback rules and
[parallel startup benchmark](../../README.md#local-burst-startup-benchmark)
unchanged. There is no daemon or option for running arbitrary projects.

## Run locally

From the repository root on Linux with procfs, use the dedicated
[benchmark environment](../../requirements.txt). With a populated uv cache
the following works offline. No Rust build or installed Burst wheel is needed.

```sh
study=benchmarks/studies/worker_reuse
uv venv --offline --python 3.12.14 benchmarks/.venv
py=benchmarks/.venv/bin/python
uv pip sync --offline --python "$py" --compile-bytecode benchmarks/requirements.txt
"$py" -m compileall -q python/pytest_burst
"$py" -m pytest -q "$study"
"$py" "$study/reuse_study.py" --repeats 6 --output /tmp/worker-samples.jsonl
```

Choose a new output file or omit `--output`. Run one timing campaign at a
time. The driver permits 1–20 pairs per suite and times out a request after
30 seconds. It closes each private template at the end of that suite. The
two unsafe controls below are exercised only by the tests.

## Results

[Validated samples in launch order](samples.jsonl) from checkout `030ec4e`,
CPython 3.12.14, pytest 9.2.0, Linux x86-64 on a shared Intel Core i9-9880H.
Each cell is a median in ms over six requests, except **prime** which is one
initial request including template startup. No outliers were dropped.

| Suite | Mode | Python | pytest import | Worker imports | Dispatch | Init | Pickup | First body | Total |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Focused | exec | 12.16 | 100.62 | 0.93 | 113.76 | 29.33 | 6.15 | 149.27 | 187.95 |
| | prime | 12.24 | 96.59 | 0.71 | 110.38 | 36.79 | 6.98 | 154.15 | 207.29 |
| | fork | — | — | — | 0.90 | 33.57 | 6.42 | 41.01 | 91.28 |
| Files | exec | 11.90 | 98.39 | 0.81 | 111.02 | 29.45 | 3.36 | 143.71 | 316.09 |
| | prime | 13.03 | 101.64 | 0.92 | 116.63 | 35.01 | 3.79 | 155.42 | 318.96 |
| | fork | — | — | — | 0.95 | 33.21 | 3.59 | 37.83 | 211.99 |
| Params | exec | 11.66 | 100.63 | 0.85 | 113.06 | 28.35 | 7.27 | 150.18 | 256.41 |
| | prime | 11.46 | 92.21 | 0.75 | 105.38 | 30.95 | 7.15 | 143.48 | 246.69 |
| | fork | — | — | — | 0.92 | 33.48 | 7.62 | 41.86 | 158.66 |

Subtracting fork from exec within each pair gave median first-body savings
of 107.72, 107.18 and 106.97 ms respectively. All 18 pairs improved on both
first body and completion. Most of the saving comes from avoiding repeated
pytest imports. The child still pays for a new pytest session and collection.
The first request pays the preload cost. These small, local samples cannot
predict end-to-end speedup with concurrent workers, discovery or other plugins.

## What is measured

[The driver](reuse_study.py) generates integer round trips. Focused selects
case 42 from a 128-case module. Files runs 32 modules of four cases. Params
runs all 128 cases of one module. Each suite gets a fresh serial pytest
reference, one prime, then adjacent fresh interpreter (`exec`) and reused
template (`fork`) requests with alternating order. The project files stay
fixed. Each request gets its own pytest cache and run ID. Installed bytecode
and OS caches can be warm. The helper uses `-B`, a fixed hash seed and
explicitly disables third-party plugin autoload in all modes. Configured
plugins still load. The worker imports Burst from the checkout.

[The helper](worker_host.py) uses the real Python `Worker.start()` with
buffered JSON commands and events. Each request gets a new worker object
and pytest session. The normal template never runs tests or imports project
code. It checks for a single thread before forking, waits for a clean child
exit, then acknowledges completion. No Rust controller, preflight, actual
scheduler round trips or fallback participate in this measurement.

- Times use the same monotonic clock across processes. **Dispatch** runs
  from just before launch or the request byte to the helper starting work.
  For exec and prime it **includes** Python through the first script marker
  (including process creation), `import pytest`, then remaining helper and
  worker imports. Prime and fork also include forking.
- **Init** runs from dispatch through reading the request and configuring
  pytest to the worker emitting `ready`. **Pickup** runs from there through
  collection and setup to a marker called as the first statement in the test.
  For each row, first body equals dispatch + init + pickup. Independently
  computed medians need not add up.
- **Total** goes through session shutdown, writing the result and exit
  (EOF for exec, parent acknowledgement for fork). Generation, preparing
  the request file, validation and final template shutdown are outside it.
- The validator checks the generated selection, ordered body entries,
  setup/call/teardown outcomes and status against both serial and worker
  results. It also checks worker task IDs, collected IDs, item indices,
  completion and timestamp order. A mismatch aborts before publishing samples.
  The first JSON line holds metadata. Remaining rows store nanoseconds.

## Isolation and invalidation

[The regression tests](test_worker_reuse.py) change one input at a time,
preserving file size and mtime. Each edit turns a passing run into a failure
or selects a different, failing test. Fresh serial pytest checks the expected
result. Repairing the source restores the passing fork result.

| Change | Repeat pytest in place | New child of the clean template |
| --- | --- | --- |
| Test body, imported helper or dependency outside the project | Stale pass | Correct failure |
| Fixture in an explicit `-p` plugin | Stale pass | Correct failure |
| Session fixture in `conftest.py` | Correct failure | Correct failure |
| `pytest.ini` changes `-k` selection | Correct new failure | Correct new failure |
| Unchanged test mutates the environment and builtins | Leaks into next run | Clean, distinct run IDs and paired fixture setup/teardown |

Deleting an import produced a collection error with no bodies. A child crash
aborted the host without reusing a previous result. Two counterexamples
limit what process isolation can promise.

1. Intentionally importing the dependency in the parent before forking
   produced a **stale pass** after editing it. Restarting the template picked
   up the change. There is no automatic invalidation of preloaded modules.
2. Seeding a timestamp-based dependency `.pyc` before a same-size, same-mtime
   edit fooled **both** exec and fork. `-B` prevents writes but permits reads.
   Removing only that synthetic cache restored the expected failure.

A production design would need a trustworthy way to invalidate the template
when its interpreter, environment, import paths, preloaded packages or native
libraries change. A lockfile or source timestamps alone would miss cases.
Fork also inherits descriptors and runtime state, and filesystem or external
side effects can outlive a child. Native fork safety, threaded launchers,
edits during a run, cancellation, memory cost and other platforms remain
unverified. Keep this prototype confined to its generated inputs.
