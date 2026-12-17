# Cold pytest-burst wheel study at 2610f88

[Timings and setup deltas](results.md) · [Validated invocations](raw.jsonl) ·
[Environment and wheel digest](metadata.json)

[Separate repeat](repeat/results.md) · [Repeat invocations](repeat/raw.jsonl) ·
[Repeat environment](repeat/metadata.json)

## Findings

- **Small full suite, quieter repeat (30 runs).** Native Burst reached setup
  at a median 239 ms and exited at 348 ms. The plugin was within 1 ms on both
  metrics. Both beat xdist (289 / 401 ms) and lost to serial (129 / 207 ms).
  Native Burst missed the 200 ms cold setup target on this host.
- **Focused light test (30 runs per size).** In the quieter repeat, adding
  100,000 unrelated items delayed median setup by 117–123 ms across the four
  runners. The initial pass showed much larger changes (268–685 ms) as host
  load rose. Those differences cannot be attributed to suite size alone.
- **Skewed full suite, quieter repeat (30 runs).** Burst still started about
  51 ms before xdist, but both entry points took 672 ms to exit versus
  565.5 ms for xdist and 531 ms for serial.
- **One 10,000-item file (five runs).** Both Burst commands started sooner
  than xdist but finished later. Median exit was 8.39 s native, 8.46 s via
  pytest, 6.88 s with xdist and 6.25 s serial.
- **Expanded full pilots (one run per cell).** On all three shapes both
  Burst commands reached setup in under a second, then took 129–168 s to
  finish versus 63–68 s for xdist and 54–58 s serial. In the 110,000-item
  case both Burst commands started in an added file. The other runners
  started in the original large file. The negative setup deltas there
  measure time to *any* test, with a different first test.

## What ran

The Linux release wheel was built at
`2610f8871b1992ef7cc35f79b6344b654fd9aca7` with the locked Rust dependencies.
The installed binary and Python modules matched the wheel byte for byte.
The four commands used the same CPython 3.12.14 environment, pytest 9.2.0,
xdist 3.9.0 and [pinned dependencies](../../requirements.txt).
Third-party plugin autoload was disabled. All commands loaded the same
[trace probe](../../probe/burst_bench_probe.py).

| Runner | Command | Additional plugin selection |
| --- | --- | --- |
| Serial | `pytest` | None |
| xdist | `pytest -n auto --dist=worksteal` | `xdist.plugin` |
| pytest + Burst | `pytest -n auto --dist=worksteal` | `pytest_burst.plugin` |
| Native burst | `burst -n auto --dist=worksteal` | Launcher selects `burst` in pytest |

`PYTEST_XDIST_AUTO_NUM_WORKERS=2` fixed the parallel worker count.
The [generator](../../suites.py) used seed 42 and the harness set
`PYTHONHASHSEED=0`. Light has 8 files × 16 integer round trips. Skew adds
20 ms of sleep to each item in one non-target file. Large-file has 10,000
parameters in a single file. Expansion adds 1,000 other files × 100 items.
Full runs execute them all. Focused runs append only
`test_0000.py::test_roundtrip[0]` and execute one item, even in the large file.
The skew delay never runs in the focused case.

## Measurement and controls

[cold_study.py](cold_study.py) runs the existing [harness](../../bench.py) one invocation
at a time. For each shape, selection and size it first validates a separate
cold serial reference, then rotates the four commands by one place each
round. The groups run in the fixed order in `CASES`. Every invocation gets
fresh processes, suite copy, probe, home, temporary and cache directories.
The interpreter, packages and OS page cache are shared. Suite creation and
copying happen outside the timed interval.

The parent starts a monotonic clock immediately before launch. First setup
is the earliest worker or serial entry into `pytest_runtest_setup`, before
fixture setup. Exit includes startup, collection, test work, reporting,
teardown and draining output. Probe imports, per-item hooks and buffered
trace writes cost time, especially for tiny tests. No overhead is subtracted.
These timings alone cannot establish overlap with collection.

Before accepting a row, the [validator](../../validation.py) requires the
generated IDs, exactly one execution per ID, ordered passing setup, call and
teardown reports, the expected worker IDs and counts (including idle workers),
and exit zero. Parallel controller reports must match independently. The
native launcher at this revision also starts pytest. The old validator
accepted a missing native controller trace even with no forwarded reports.
This study closes that gap outside the timed interval.

The JSON lines retain launch order, commands with executable basenames,
the first node, times in nanoseconds, counts, worker IDs and the SHA-256 of
sorted expected node IDs joined by newlines. Iteration zero is an excluded
reference. Trace validation happens live. [report.py](report.py) regenerates
the IDs and checks the saved schedule, identity hashes, first nodes, counts,
workers, commands, timing order and exit statuses before summarizing.

## Sample sizes

All 1,712 samples and 18 serial references passed validation.
The initial pass schedules 30 rounds per engine for both 128-item suites
and every focused selection. The single 10,000-item file gets five full
rounds. Each expanded full suite gets just one round per engine. The first
expanded group alone took over eight minutes including the reference.
Thirty rounds on three expanded shapes would take hours on this host.
For these pilots the runner order is always serial, xdist, pytest + Burst,
then native. Order and load can affect the differences. The report gives
a median for five or 30 rounds, and only reports p95 for 30 (rank 29).
At that sample size the p95 is the second-slowest observation for each metric.

During the first pass, background work rose sharply between the two light
focused groups. The second pass repeats all six 30-round light and skew
groups, including both sizes of the focused selection. It uses the same
wheel, schedule within each group and independent references. The two
passes are reported separately. No measured outliers are dropped.

## Machine and interference

One Intel Core i9-9880H host with 8 cores, 16 hardware threads and about
31 GiB of RAM ran Linux x86-64. The driver and descendants shared affinity
12–15 on four distinct physical cores. Their SMT siblings 4–7 were available
to other processes. Temporary suites and traces used tmpfs. Frequency scaling
and turbo were enabled. Other builds and tests shared the machine.

`load1` is the host one-minute load average just before each invocation,
including recent benchmark activity. `other_cpus` estimates average logical
CPUs busy elsewhere from the change in host busy ticks less driver and child
CPU time, divided by wall time. That wider interval includes copying and
validation. Accounting granularity can produce small negative estimates.
Neither metric measures contention on a particular core.

## Reproduce

From the repository root with this study checked out, rebuild the measured
source separately. Use Linux with the indicated CPUs available, uv 0.12.10,
Rust and Cargo 1.100.1 and a fresh virtual environment. The wheel hash
identifies this build. Rebuilding from the archive reproduced the installed
Python code and native executable byte for byte. Only the wheel's software
inventory (build paths, timestamp and UUID) and its checksum in `RECORD`
differed. The measured executable's SHA-256 was
`ef291567d962043009df39bd5a6231641a622a4cad161fd5d485f7bf9fedbc9f`.

```sh
study=benchmarks/studies/cold_2610f88
mkdir -p build/source
git archive 2610f8871b1992ef7cc35f79b6344b654fd9aca7 | tar -x -C build/source
uv venv --python 3.12.14
uv pip sync benchmarks/requirements.txt
printf 'maturin==1.16.0\n' > build/constraints.txt
CARGO_BUILD_JOBS=2 uv build --wheel --python .venv/bin/python \
    --build-constraints build/constraints.txt --out-dir build/wheel build/source
uv pip install --no-deps build/wheel/*.whl
uv pip check
.venv/bin/python -m pytest -q benchmarks/test_bench.py "$study"
taskset -c 12-15 .venv/bin/python "$study/cold_study.py" build/wheel/*.whl build/cold
.venv/bin/python "$study/report.py" build/cold/raw.jsonl
# After the first pass, with less competing work
taskset -c 12-15 .venv/bin/python "$study/cold_study.py" --repeat-small build/wheel/*.whl build/repeat
.venv/bin/python "$study/report.py" --repeat-small build/repeat/raw.jsonl
```

To rebuild just the published tables with Python 3.10 or newer, run
`python benchmarks/studies/cold_2610f88/report.py benchmarks/studies/cold_2610f88/raw.jsonl`.
This needs only the standard library. Use a new output directory for each
timing run. A validation error aborts the run. Keep diagnostic logs private.
