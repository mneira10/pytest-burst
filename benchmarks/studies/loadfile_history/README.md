# When equal file sizes hide unequal execution times

Four files A through D each select two tests. Each pair of tests sleeps
for a total of 480, 120, 300 or 20 ms respectively. With two workers and
immediate lookahead, the initial assignments decide all four owners.
After the first dispatch each worker already knows the first item in
its next file. There is no unclaimed work to steal.

## Model and controls

For each worker, add the costs of its files in execution order. The
larger total is the predicted time until both workers finish, assuming
simultaneous starts, unchanged file costs and zero overhead. The
[Rust tests](../../../src/coordinator/placement.rs) apply the production
pairing rule to these inputs. Times are milliseconds.

| Case | Costs in file order | Cold gw0 / gw1 | Repeat gw0 / gw1 | Cold peak | Repeat peak |
| --- | --- | --- | --- | ---: | ---: |
| Uneven costs | 480, 120, 300, 20 | AC / BD | CB / AD | 780 | 500 |
| Uniform | 100, 100, 100, 100 | AC / BD | AC / BD | 200 | 200 |
| Already balanced | 480, 300, 20, 120 | AC / BD | AC / BD | 500 | 500 |
| Small absolute gain | 48, 12, 30, 2 | AC / BD | AC / BD | 78 | 78 |
| Small relative gain | 2000, 40, 100, 5 | AC / BD | AC / BD | 2100 | 2100 |
| Three files | 700, 500, 400 | AC / B | BC / A | 1100 | 900 |
| Costs drift after three-file run | 300, 800, 500 | AC / B | BC / A | 800 | 1300 |

In the last row the cache still predicts the preceding row's costs.
A changed fixture, service or machine load can reverse the benefit even
if the test files and selection stay identical. The 50 ms and 10% gates
are conservative heuristics, with no guarantee against such a reversal.
When exploring variable workloads, compare against `PYTEST_BURST_HISTORY=0`.

## Installed check

[run_case.py](run_case.py) ran the first row with two installed development
wheels on Linux x86-64, CPython 3.12.14, pytest 9.2.0 and the pinned
[benchmark dependencies](../../requirements.txt). Each pair used the same
temporary project, starting with an empty cache. No timings were seeded.
The command was `python -m pytest -n auto --dist=loadfile` with both xdist
entry points disabled and four explicit files. A fresh
[placement observer](../placement_tail/observe.py) validated each launch.
It checks the manifest on both workers, actual execution, worker and
controller reports, outcomes, file grouping, order and every next item.
It rejects fallback. Each launch had exactly two active workers with
four calls apiece and no extra plugins.

| Wheel | Launch | gw0 / gw1 | First protocol start to last protocol end (ms) | Launch to exit (ms) |
| --- | --- | --- | ---: | ---: |
| Base `b36416d` | First | AC / BD | 785.6 | 4938.4 |
| Base `b36416d` | Repeat | AC / BD | 786.1 | 3528.5 |
| Candidate | First | AC / BD | 785.8 | 3819.2 |
| Candidate | Repeat | CB / AD | 505.8 | 3222.7 |

All four launches matched the eight generated IDs and their passing
setup, call and teardown phases. The selection digest was
`274006be34ce95a5358ae3bedad41695d162d19ef23a08eb809e118253773d3f`.
The outcomes digest was
`8b3c52400e3a39e9546fb6b1ccb9cfed3d08474caa2de9d7a7bda38efeaacf39`.

These are single observations under a shared one-CPU, 20% quota.
The protocol interval excludes startup, file hashing during collection
and cache publication. Total wall time includes those costs plus quota
delays. These runs cannot determine cold-run overhead, overall throughput
or gains on real projects. Long files, unequal counts and selections with
more than two files per worker retain the existing scheduler.

## Reproduce

Use the same checkout of this driver with the respective wheel installed
in a clean [benchmark environment](../../README.md). From the repository
root run the first command with the base wheel and the second with the
candidate. The driver rejects assignments that differ from the model,
which can happen if timing noise changes the order.

```sh
python -I benchmarks/studies/loadfile_history/run_case.py --baseline
python -I benchmarks/studies/loadfile_history/run_case.py
cargo test --locked --bin burst coordinator::placement
```
