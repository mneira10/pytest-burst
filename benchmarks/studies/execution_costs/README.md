# When to reserve the next placement unit

A worker needs the next unit's first item **before its final protocol**.
Reserving that unit at dispatch can leave a faster peer with nothing to do.
On two small generated workloads, delaying the reservation let the peer
finish another whole file and saved about 52 ms after the first call.
The [attrs archives](../placement_tail/README.md) have no file costs or
worker finish times. These fixtures cannot establish the cause of those
results or predict a win on an upstream suite.

## Where the time went

With the original Linux wheel binary and the Python package from
`e8003f940d5ad87cb3d2b82706a7739dee55006a`, two workers shared CPU 2.
[worker_timeline](../worker_timeline/README.md) gave 64 calls per worker
for both `light` and `skew`. Finish gaps were 2.8 and 326.0 ms. The latter
includes 320 ms of requested sleeps in one indivisible file. The last
protocol to exit took 88.9 and 85.3 ms including shutdown and output drain.

A separate diagnostic on 8 × 16 integer round trips used the
[placement observer](../placement_tail/observe.py) and timed the following
functions in a private copy of its probe. To repeat the attribution, wrap
the bound methods at session start after the regular probe starts, take
`time.thread_time_ns()` immediately before and after each invocation, then
sum by process on cleanup. Worker methods are on the registered
`__main__.Worker` plugin and its events stream. Count JSON calls from
session start, including the manifest and control traffic.

| Path | Invocations | Total thread CPU (ms) |
| --- | ---: | ---: |
| Controller `_controller._replay`, including pytest hooks | 384 | 15.13 |
| Both workers, `json.dumps` | 406 | 5.60 |
| Both workers, `Worker.serialize` | 384 | 4.00 |
| Controller `json.loads` | 401 | 3.42 |
| Both workers, event writes + flushes | 406 of each | 1.40 |

These costs include timer overhead. Flush wall time was 27.7 ms summed
across workers, including waits and scheduling. It overlaps other work.
This does not measure all IPC or isolate Rust CPU. Report reconciliation
still handles every phase. Placement itself schedules eight units, with
no per-item scheduling round trip. Gaps between protocols totaled 9.5
and 3.7 ms per worker including dispatch and observation. The largest
elapsed interval after the protocols includes process cleanup and is
unsafe to skip. Preserving streaming, hook calls and shutdown leaves
avoidable waiting for reserved files as the clearest measured opportunity.

## Two-worker comparisons

[Raw launch order](samples.csv) includes every paired launch, earliest
call, remaining time, wall time, active calls per worker and sampled
temperatures. Use adjacent rows within a pair. Each comparison uses
matching unoptimized Rust builds, separate from the attribution runs.
`profile` adds hook monitoring and checks the exact next item, grouping
and order. In those pairs the finish gap went from 99.8 to 1.5 ms on
`few` and from 167.5 to 60.2 ms on `skew`. In each base run file 2 was
reserved by the slower worker. Its protocols took 49.9 and 52.3 ms,
respectively. In the candidate it ran on the peer. Base gaps between
protocols were under 0.6 ms per worker in both fixtures.

The table gives candidate minus base in milliseconds for the separate
ordinary probe runs. Each cell lists pairs in order. A slash separates
the initial experiment from the final version with the mixed-size guard.
A dash means there was no pair in that stage.

| Shape | Items per file | Checkpoint | First call to exit | Launch to exit |
| --- | --- | --- | --- | --- |
| few | 64, 24, 18, 12, 10 | yes | −51.5, −53.3 / −52.2 | −54.0, −55.9 / −50.8 |
| skew | 4 × 32 | yes | −52.3, −51.5 / −52.1 | −47.9, −66.1 / −50.9 |
| light | 8 × 16 | yes | +1.6, −1.3 / +2.3 | +0.9, −3.3 / +3.5 |
| mixed | 9, 7, 7, 7 | yes | – / +1.6, +0.8 | – / +47.5, −1.3 |
| five | 10, 9, 8, 4, 4 | yes | −1.2, −5.2 / – | −2.8, −16.5 / – |
| three | 45, 30, 25 | yes | +1.1, −13.8 / – | +33.7, −22.9 / – |
| four | 45, 30, 25, 5 | yes | 0.0, −11.1 / – | −1.7, +20.1 / – |
| last | 4 × 32 | yes | −4.5, −5.4 / – | −9.2, −14.6 / – |
| small | 32 × 4 | no | +3.0 / +7.5 | +116.9 / +11.6 |
| two | 2 × 64 | no | +5.0 / – | +38.9 / – |
| single | 128 | no | +2.8 / – | −25.8 / – |

Checkpoint use follows from dispatch and successful reconciliation. Where
marked yes, both initial units have at least eight items and work remains
unclaimed, or one such unit exists in `mixed`. No candidate can finish a
deferred unit without a valid checkpoint. All-small units keep immediate
reservation, and one or two files leave nothing to claim. Both workers
collect the entire selection. Only `single` has an idle worker.

The bypass controls were slower after first call. They send the same
commands and reports as the base, with a local reservation decision per
unit and an extra state check during reconciliation. No extra IPC occurs.
On `small`, 113.8 ms of the first pair's 116.9 ms difference preceded the
first call. The second base run ended with a 91 °C sample. These tiny
shared-host samples leave small regressions unresolved. Recheck cheap
workloads on a cooled host before drawing throughput conclusions.

## Limits of the heuristic

- `few` changed from 82/46 calls to 64/64. On `skew` the faster worker
  instead ran 96 of 128. Balancing counts alone would miss that gain.
- Eight items is a heuristic to amortize one exchange. When remaining
  choices are at most the number of outstanding checkpoints, shorter
  multi-item units also wait. Otherwise in `mixed` the seven-item lane
  could take its third file at time 7 before the other asks at time 8.
  The [scheduler test](../../../src/coordinator/placement.rs) exercises
  those transitions. All four real runs kept a 16/14 split.
- Once promised to pytest, a unit cannot move. A **model** with files of
  20, 9, 4 and 4 items costing 1, 1, 1 and 3 time units per item gives
  eager finishes of 24 and 21. With deferred reservation, the second
  worker reserves the fourth file at time 8, starts it at 9 and claims
  the third at 18 before the first asks at 19. Finishes become 20 and 25.
  The measured `last` control also kept a 64/64 split despite the delay
  inside the last protocol.

## Reproduce one launch

Use the [benchmark requirements](../../requirements.txt) and an installed
Burst in a private environment. From the repository root, use the same
driver for each installation. Run one launch at a time, alternating order
and allowing cooldown between launches.

```sh
python benchmarks/studies/execution_costs/cases.py few
python benchmarks/studies/execution_costs/cases.py skew --profile
```

[cases.py](cases.py) generates all IDs and expected passing phases. It uses
the existing [measurement path](../../corpus/measure.py) on temporary
synthetic files only, with plugin discovery enabled and xdist excluded for
Burst. It rejects fallback, extra plugins, missing workers, changed
selection and mismatched reports. The profile path requires two active
workers. `few`, `mixed`, `three`, `four` and `five` request 2 ms per call.
`skew` requests 6 ms in file 0 and 1 ms elsewhere. `last` requests 100 ms
only in the final call of file 0. Other shapes have no artificial delay.

Local setup was Linux x86-64, i9-9880H, CPython 3.12.14, pytest 9.2.0,
xdist 3.9.0, CPUs 2 and 3 for paired runs, nice 15. Both disposable
environments started with the same verified wheel from `737a4ae` (SHA-256
`099ebb084f37cd81fffb7afebf32a330b1b2fa5eb57d54045c4c849d4db58a7b`).
Rust sources and manifests were unchanged through the base. All Python
package files were replaced and checked against the respective source.
For the paired launches only, each environment's binary was replaced with
its own `CARGO_PROFILE_DEV_DEBUG=0 cargo build --offline --locked` output.
The pilot predates the mixed-size guard and interrupt recheck. The guarded
pairs used `ba215c8`, before the runtime combined the two checkpoint fields
into one enum to keep task size down. No optimized candidate was timed.
Each launch acquired the shared lock, checked temperature at or below
62 °C and rested between runs. Package throttle time stayed at 5,623,944 ms.
Timing stopped after the last small pair. No upstream projects were run.
