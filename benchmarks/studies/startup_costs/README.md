# Startup and grouped node selections

Repeated selectors for one file made Burst redo work before the first test.
The controller rebuilt an absolute path for each argument. Each worker
classified the same file and walked its ancestors again for each selector,
even though those arguments shared a directory report.

## What changed

Preflight reuses a selector group only for the exact filename spelling and
another nonempty selector. It still encodes each argument, splits every node
ID and checks all selectors together for duplicates and overlap. Aliases
still pass through path validation.

During full collection, workers plan the children for each spelling once
between bare arguments. A bare file can force pytest to rebuild a directory
report, including one used by later arguments in subdirectories. The
planner resets at every bare argument. Pytest still receives the original
arguments and handles matching, order, fixtures and collection errors. The
plan lives for one collection. No imports, hooks or filesystem metadata
are cached across collections.

## Measurement

The [driver](sample.py) uses the [startup suites](../../start_suites.py),
[probe](../../probe/burst_bench_probe.py) and [validator](../../validation.py).
Each launch gets a fresh tree, cache, home and processes. Both engines use
installed entry points, pytest11 autoload, the same probe and two workers.
As in the acceptance suite, the two xdist entry points are blocked to avoid
flag conflicts. The driver rejects fallback, an unexpected distribution
switch, an inactive worker, missing or extra tests, out-of-order phases,
non-passing reports on either side or a nonzero exit.

- `nodes` selects every fourth case from the standard parametrized fixture,
  giving 320 explicit IDs across 20 files in both builds.
- `mixed` includes interleaved node IDs, a `./` alias, bare files and a
  recursively selected directory. Both this case and `nodes` request
  worksteal and use an item-reversing project hook to trigger automatic
  loadfile collection.
- `tiny` runs six files with one call each. Both small fixtures sleep for
  5 ms inside each body after recording entry.
- `wide` streams 192 files with three tests each. `sparse` streams 128
  tests from a tree with 2,048 Python modules. The driver can also run
  the full `params` fixture in streaming mode.

### Environment

Linux x86-64, Intel Core i9-9880H, CPython 3.12.14 and the
[pinned packages](../../requirements.txt) including pytest 9.2.0. Base
`e8003f940d5ad87cb3d2b82706a7739dee55006a` and the candidate each used a
separate disposable environment. Both used the same installed Linux wheel
from `737a4ae` (SHA-256
`099ebb084f37cd81fffb7afebf32a330b1b2fa5eb57d54045c4c849d4db58a7b`).
Rust sources and manifests were unchanged. In each installation the entire
Python package was replaced with that build's sources, then the files and
native executable were checked byte for byte. This exercises the updated
Python code with a shared native build. It does not validate packaging.

## Evidence

The [profiles](profiles.jsonl) come from a separate cProfile pass. A
temporary `sitecustomize` starts profiling in the controller and both
workers and saves one file per PID at exit. Counts span the process.
The small run had 314 calls to importlib's `_find_and_load` per worker,
including test imports. On the sparse fixture the controller visited
1,153 directories. The startup imports largely belong to pytest, and
preflight needs to see the sparse tree to guard against unseen conftests
and import collisions. This change leaves both alone.

The table counts direct calls by Burst for 320 selected parameters.

| Caller | Operation | Base | Candidate |
| --- | --- | ---: | ---: |
| Controller `_target_reason` | `abspath` | 320 | 20 |
| Controller `_target_reason` | `_selector_parts` | 320 | 320 |
| Each worker's `_placement_reports` | `Path.is_file` | 320 | 20 |
| Each worker's `_placement_reports` | `Path.parents` | 320 | 20 |

Pytest still ran one full collection per worker. These counts exclude
pytest's own checks. The benefit scales with repeated filenames between
bare arguments. Streaming worksteal never calls the placement planner.

[Unprofiled pairs](raw.jsonl) record the controller and worker session
starts, first body, first body on both workers and exit, in nanoseconds
from launch. The ID digest is SHA-256 over newline-joined sorted expected
node IDs. Each row represents one fresh launch.

| Selection and launcher | Order | Base first / exit (ms) | Candidate first / exit (ms) |
| --- | --- | ---: | ---: |
| Grouped parameters, native | Base first | 574.1 / 891.3 | 533.5 / 884.9 |
| Mixed, pytest | Candidate first | 377.0 / 489.6 | 376.9 / 489.1 |

The first native controller session itself moved by 40.6 ms, before
preflight ran. There is too much startup variation here to attribute the
wall differences to this change. The operation counts are the evidence
for the reduction. No upstream project was run.

A temperature guard stopped a second native grouped run before validation. Two profile
analysis blocks also reached the 88 °C cutoff. After cooling, further
commands ran with a transient 20% CPU quota (2 ms per 10 ms), including
the candidate tiny and sparse profiles. The
[quota-limited pairs](limited.jsonl) are separate checks. Only compare
within the same pair. The quota dominates their absolute times.

| Selection and launcher | Order | Base first / exit (ms) | Candidate first / exit (ms) |
| --- | --- | ---: | ---: |
| Grouped parameters, pytest | Candidate first | 3008.8 / 5178.2 | 2961.5 / 4989.7 |
| 192 files, native worksteal | Base first | 2141.4 / 8439.9 | 2102.1 / 8440.0 |

Both builds ran at nice 15 on CPU 2 only. The workers were distinct
processes sharing that CPU. Each block took the shared host lock, checked
the package temperature before starting and sampled it and the package
throttle counter while running. Blocks had cooling rests between them.
The throttle counter stayed at 5,623,944 ms.

## Reproduce

Use the driver from this revision with two fresh environments containing
the respective wheels and the pinned packages. For a Python-only change
the same native wheel can be used with both full Python package overlays
as described above. Run one invocation at a time in a cool environment.
Replace `$BASE` and `$CAND` with absolute paths to the two Python executables.

```sh
driver=benchmarks/studies/startup_costs/sample.py
"$BASE" "$driver" base burst nodes --profile
"$CAND" "$driver" cand burst nodes --profile
"$BASE" "$driver" base burst nodes
"$CAND" "$driver" cand burst nodes
"$CAND" "$driver" cand burst-pytest mixed
"$BASE" "$driver" base burst-pytest mixed
```

For the other rows use the engine and shape in the corresponding JSON
lines. Run the same Python and pytest versions for the caller-specific
profile counters. Interpreter internals can change between releases.
