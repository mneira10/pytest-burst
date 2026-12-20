# Checking where time goes after the first call in loadfile

## What the attrs results establish

In [c3c51a4](../corpus_c3c51a4/data/attrs.json) and
[ee17ca8](../corpus_ee17ca8/data/attrs.json), all six Burst runs switched
to `loadfile`. The serial selection and outcome hashes agree across studies.
Of 1,432 selected items, 1,422 reached the call hook. Burst workers made
1,043 and 379 calls every time. xdist workers made 695 and 727. Within
each parallel invocation the two workers' first calls were under 0.5 ms
apart.

Both archives list the Hypothesis entry point. Its presence alone was
sufficient for [preflight](../../../python/pytest_burst/preflight.py)
to request full collection on both revisions. Other checks, including
`collect_ignore`, run first. The records retain the switch flag and omit
the printed reason, so we cannot say which check fired first.

Use the [worker timeline calculation](../worker_timeline/README.md) on each
archive, subtracting xdist from Burst **within each round**. The boundary
is the earliest executor call in each invocation. Values are milliseconds.

| Archive | Round | Launch to first call | First call to exit |
| --- | ---: | ---: | ---: |
| c3c51a4 | 1 | +65.0 | +379.8 |
| c3c51a4 | 2 | +87.9 | +148.6 |
| c3c51a4 | 3 | −85.6 | +134.6 |
| ee17ca8 | 1 | −25.7 | +387.9 |
| ee17ca8 | 2 | −19.6 | +192.9 |
| ee17ca8 | 3 | −47.3 | +342.6 |

The second interval includes reporting, shutdown and output drain.
Neither archive records the file manifest, individual costs, steals or
worker finish times. The earlier study also recorded throttling on attrs.
These are the original observations, with no new benchmark or score.

## Why counts cannot identify the slow worker

[Placement](../../../src/coordinator/placement.rs) groups by pytest file
path and sorts by selected item count. With two workers it initially
claims two active files and up to two exclusive reservations for pytest's
`nextitem`. Only unclaimed whole files can move. With two workers, the
pairing change between archives applies only to three or four files and
only if it lowers the peak assigned item count. We do not know how many
files attrs selected.

Consider five **invented** files in descending order with 715, 240, 200,
139 and 138 items. Ten skip in setup in the first file. Suppose the first
two files cost 10 and 20 time units. The first worker advances to file 3
and claims file 5 before the other worker advances to file 4. With file 4
costing 4 and file 5 costing 5, the [deterministic example](test_placement_tail.py)
gives these finishes, ignoring dispatch costs.

| File 3 cost | gw0 calls | gw1 calls | gw0 finish | gw1 finish |
| ---: | ---: | ---: | ---: | ---: |
| 4 | 1,043 | 379 | 19 | 24 |
| 9 | 1,043 | 379 | 24 | 24 |
| 14 | 1,043 | 379 | 29 | 24 |

Stable file sizes and sufficiently similar completion order could explain
the repeated split. A costly indivisible file, expensive setup or teardown,
and delays outside test execution remain possible. An item-count change
could move work to the worker that already finishes last.

## Inspect one prepared suite

Run the local tests from the repository root in the
[benchmark environment](../../README.md) with a wheel installed.

```sh
python -m pytest -q benchmarks/studies/placement_tail
```

The opt-in diagnostic requires an **already prepared** Linux offline
[measurement tree](../../corpus/README.md) with only the disposable
`project/` and `env/` built for `/work`, the same base Python, uv,
Bubblewrap and a matching successful serial collection and reference
in the corpus JSON format. Verify the revision, dependencies and installed
wheel independently. The regular runner discards its temporary tree.
The diagnostic does no fetching, building, serial runs, repeats or scoring.

For an authorized isolated check, supply the original command including
its worker option and selectors. Set `--workers` to the expected worker
count (default two). This example assumes the command was `pytest -n auto`.

```sh
python benchmarks/studies/placement_tail/diagnose.py burst \
    --work "$prepared" --reference "$serial_record" --command 'pytest -n auto' \
    --output "$private_dir/placement.json"
```

Choose `xdist` for an independent diagnostic of that engine. Each invocation
launches one pytest command with the usual engine exclusions. It preserves
project settings and plugin discovery and disables Burst history. It uses the
read-only offline sandbox and a fresh writable copy. It never retries on
the host. Use only self-contained projects without extra installer or
service requirements. The timeout applies to pytest (90 seconds by default).
Use existing resource and cooling limits. A prepared suite runs arbitrary
code inside the shared-kernel sandbox.

The new report is owner-only. Keep it outside results and source trees.
File numbers are zero-based in first appearance order in each run's worker
manifest. If collection order changes they can refer to different files.
Only `--paths` adds the corresponding sandbox paths. Raw node IDs,
traces and captured output stay inside the namespace. Treat reports as
untrusted and private. Monitoring hooks and writing profiles affect times.

## Interpret the report

The [adapter](probe.py) keeps the real-suite adapter's four hooks and
observes complete pluggy calls. The [reader](observe.py) binds profiles to
process traces, checks plugin lists, ordered manifests, serial hashes,
actual calls and forwarded reports via the existing validators. Burst must
use loadfile, keep every file together in collection order and supply the
observed next item across file boundaries. Fallback, failures, missing
protocols, idle workers with no protocol, duplicate IDs or invalid intervals
abort the diagnostic.

- Each worker's `segments` are contiguous runs of one file in execution
  order. In Burst the first two, when present, show the initial active
  file and reservation. Later files may have been stolen. The observer
  does not infer a steal from completion order. xdist can split a file.
- Compare `items`, `calls`, `call_ns` and `protocol_ns`. Skipped setups
  still consume protocol time. A worker with only skipped setups has
  zero calls and a null `first_call_ns`. Protocols include reporting and
  fixtures. Call time is nested within protocol time. Both include waits.
- `tail_gap_ns` measures the difference from the latest worker's last
  protocol end. It cannot establish CPU idleness or how much work could
  safely move. Inspect the last file and its reservation before considering
  a change to placement.
- `gaps_ns` covers time outside collection and protocols from worker session
  start to its last protocol end, including barriers, dispatch and observer
  work. Compare `collection_start_ns + collection_ns` to
  `first_protocol_ns` to separate the wait after collection from later gaps.
  `after_workers_ns` runs from the latest protocol end through output
  drain. A long interval here warrants checking reporting and shutdown.

All offsets use launch as zero. For each worker separately,
`session_ns + collection_ns + protocol_ns + gaps_ns + tail_gap_ns + after_workers_ns = exit_ns`.
Worker intervals can overlap. This diagnostic cannot establish a speedup.
