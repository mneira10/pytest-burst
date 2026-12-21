# Benchmarking pytest startup

For a hosted comparison of an optimized wheel with serial pytest and xdist,
use the [manual Actions workflow](hosted/README.md). The default runs generated
cases only. The pilot and full corpus require an explicit scope selection.

Run the benchmarks from the repository root with Python 3.10 or newer. The
original comparison harness and its tests need no project build. Use a dedicated
environment so every engine gets the same interpreter and dependencies.

```sh
uv venv --python 3.12.14 benchmarks/.venv
uv pip sync --python benchmarks/.venv/bin/python benchmarks/requirements.txt
. benchmarks/.venv/bin/activate
python -m pytest -q benchmarks
```

## Local Burst startup benchmark

Use this loop while editing Burst. It measures the full selection from the
current checkout on one machine. It needs stable Rust and the Python environment
above. No wheel, CI runner, or network service is needed for a measurement once
the dependencies are cached.

```sh
# From the repository root with the benchmark environment active
python benchmarks/startup.py --output target/start-main
# Edit the Python or Rust sources, then rerun
python benchmarks/startup.py --against target/start-main
# Screen one change quickly, then confirm across more runs and larger suites
python benchmarks/startup.py --suites tree --repeats 1
python benchmarks/startup.py --suites sparse --repeats 1
python benchmarks/startup.py --against target/start-main --repeats 8 --output target/start-next
python benchmarks/startup.py --against target/start-main --large --repeats 1
```

Each invocation builds the locked release binary incrementally and copies it
and the current Python package before timing. Local edits count. Use a fresh
`--output` directory to save the candidate in `build/` with `results.json`,
including build hashes, machine details, options, per-worker timings, counts,
and the summary. With `--against`, only use trusted local output. The runner
checks the copied build against its hash in `results.json` to catch accidental
edits, then runs both builds on the same workloads, alternating which runs
first. Both copies begin with empty Burst bytecode caches. Leave the
machine idle and run one benchmark at a time. If repeated launches heat up
the machine, add `--cooldown 5` to pause five seconds between samples.
Pauses are outside the timed interval and disabled by default.

The default is three rounds of `pytest -n auto --dist=worksteal` on four
workers. Use `--workers` to change the count. Each sample gets new processes,
suite files, probe, home and caches. Installed dependencies, OS caches and Burst
bytecode may be warm. The probe and Burst plugin load explicitly with autoload
disabled. The harness sets `PYTEST_BURST_EXECUTABLE` to the copied binary.
The timeout defaults to 600 seconds per invocation. On POSIX a timeout
allows up to six more seconds for pytest to shut down its workers.

| Shape | Weight | Default full run | `--large` full run |
| --- | ---: | --- | --- |
| `wide` | 40% | 192 files, 576 tests in one directory | 2,048 files, 6,144 tests |
| `tree` | 40% | Same tests across 48 directories with unrelated Markdown and JSON files | 512 test directories, 6,144 tests |
| `params` | 20% | 20 modules with 64 cases each | 20 modules with 5,000 cases each |

For quick iterations on discovery, `--suites sparse` scans the same layout
as the large tree with one test per service. It has 2,048 Python files,
4,096 Markdown and JSON files, and 128 tests. The other Python files are
application modules. With `--large` these counts quadruple. This diagnostic
is opt-in and carries the same relative weight as `tree` if combined with
other shapes. Check promising changes against the full test-heavy tree too.

**Lower scores are better.** For each launch, measure elapsed time from just
before process creation to the first statement in each worker's first
test body, after setup. Average the mean and the maximum of those times with equal
weight. This charges for every waiting worker and gives extra weight to the
last worker to start. Take the weighted mean across shapes within a round,
renormalizing the weights when using `--suites`. File discovery gets 80% of
the default weight. Report the median round score and its median absolute
deviation (MAD). With `--against`, the percentage compares the two median
scores. The paired change is the median of the candidate score minus the
baseline score within each round. Negative values mean faster starts. Check
how many rounds improved and run more pairs if the measures disagree or
changes are small. Single rounds are useful for screening only.

The table shows medians in milliseconds. `controller` is launch to controller
session start. `workers` averages the time from that point to each worker
session start, including preflight, process launch and pytest initialization.
`first`, `mean` and `all` measure launch to the earliest,
average and latest worker's first call. `pickup` averages the interval from
each worker's own session start to its first call, including scheduling,
collection and fixture setup. `exit` includes all execution, reporting and
shutdown. Inspect it for throughput regressions. Neither suite generation
nor validation counts toward these times.

Every trial runs to completion. Each generated test records its own node ID
on entry. Every ID must appear exactly once with passing setup, call and
teardown reports on the workers and matching reports in the controller.
Every requested Burst worker must execute a test. A
fallback, idle worker, failed test or invalid trace aborts the run without
a score. Use fewer workers if the suite is too small. The generator tests
check the default node sets against serial pytest outside the iteration loop.

## Comparing engines and suite growth

```sh
python benchmarks/bench.py --suites light --repeats 1 --extra-tests 10 \
    --output benchmarks/results/smoke
```

The smoke run checks the harness. Use a new output directory for each run.
For the full baseline, keep the machine idle, use the same worker count and
run each command separately. The defaults run hundreds of processes and
millions of test cases. Allow ample time, memory and temporary storage.

```sh
python benchmarks/bench.py --state cold --workers 2 --output benchmarks/results/cold
python benchmarks/bench.py --state warm --workers 2 --output benchmarks/results/warm
```

## Workloads

Each shape runs first by itself, then with 100,000 additional items in
1,000 unrelated modules. Both sizes run the full suite and the same single
node, `test_0000.py::test_roundtrip[0]`. Each item checks an integer round
trip. Seed 42 controls parameter order and the location of slow tests.
Adding files leaves the original modules byte-for-byte unchanged.

| `--suites` | Original workload |
| --- | --- |
| `light` | Eight modules with 16 parametrized items each |
| `skew` | The same items with 20 ms of sleep per item in one non-target module |
| `large-file` | 10,000 parametrized items in a single module |

The harness generates suites in temporary directories. To inspect a small
suite independently, give the generator a new directory outside the checkout.

```sh
python benchmarks/suites.py /tmp/burst-example --suite skew --extra-tests 10 --seed 42
(cd /tmp/burst-example && pytest 'test_0000.py::test_roundtrip[0]')
```

## Engines and state

`--engines` defaults to `serial xdist`. The harness runs console scripts from
the benchmark environment, disables third-party plugin autoload and supplies
the probe and selected plugin via `PYTEST_PLUGINS`. Focused commands append
only the node ID. `PYTEST_XDIST_AUTO_NUM_WORKERS` fixes the worker count
without changing the CI command. The harness checks the observed worker IDs
and counts, including idle workers.

| Engine | Full command | Additional plugin |
| --- | --- | --- |
| `serial` | `pytest` | None |
| `xdist` | `pytest -n auto --dist=worksteal` | `xdist.plugin` |
| `burst-pytest` | `pytest -n auto --dist=worksteal` | `pytest_burst.plugin` |
| `burst` | `burst -n auto --dist=worksteal` | None |

- **Cold** gives every invocation a fresh suite copy, probe, home, temp
  directory and cache/state directories. The installed interpreter and
  packages are shared. OS page caches may already be populated.
- **Warm** primes each baseline engine once per shape, size and selection.
  Subsequent invocations reuse that copy and its filesystem state. Every
  invocation still launches fresh processes. The prime is validated separately
  and excluded from the summary.

Both cold Burst commands require a `pytest-burst` wheel installed in the
same environment. Pass `--engines serial xdist burst-pytest burst` to compare
all four engines. The harness loads the probe in the controller and workers
through `PYTEST_PLUGINS`. Burst recognizes the probe only with
`BURST_BENCH_TRACE` set and the expected session, setup, call and reporting
hooks. Adding a collection hook triggers serial fallback. Missing worker
evidence aborts the benchmark so a fallback cannot count as a parallel run.
Warm Burst is rejected until it has a verifiable reset and priming protocol.

## Validation and timing

The harness checks a separate cold serial pytest reference before every
shape, size and selection. The reference, primes and samples must all match
the generated set of IDs, with exactly one test call and passing setup,
call and teardown reports in order for each ID, plus exit status zero.
The pytest controller's forwarded reports are checked independently from
the workers. A mismatch aborts the series, saves process output in
`failed.log` and prevents a summary. The default timeout is 600 seconds
per invocation. Adjust it with `--timeout`.

The parent reads the monotonic clock immediately before launching the
process and after it exits and output has drained. The probe timestamps
entry to the first `pytest_runtest_setup` in each local pytest session,
before fixture setup. The earliest timestamp wins, independent of report
delivery order. Startup, collection, cache checks, teardown and reporting
all contribute to elapsed time. Generation, copying, trace validation
and aggregation happen outside the measured interval.

The probe has no collection hooks and lives outside the suite. Its import
and trace opening add startup overhead. The per-item call hook and report
hooks write buffered records to one file per process. This adds CPU and I/O
cost to total time, especially for short tests. No overhead is subtracted.
The measurements alone cannot establish that execution overlapped collection.

## Results

Publish these three files together for a completed run. Check local paths
and environment details before sharing. Generated suites and traces are
discarded.

- `metadata.json` records UTC start, OS, CPU, affinity where available,
  Python, installed package versions, selected plugins and CLI options.
- `raw.jsonl` records each validated invocation, including kind
  (`reference`, `prime` or `sample`), command, state, first node, elapsed
  nanoseconds, workers, pass count, exit status and SHA-256 of the sorted,
  newline-joined node IDs.
- `summary.json` groups samples by shape, selection, engine and state.
  Each size gets the median and nearest-rank p95 of `first_setup_ns` and
  `exit_ns` over 30 repetitions by default. `first_setup_delta_ns` subtracts
  each original statistic from its expanded counterpart. Positive values
  mean setup started later after adding unrelated tests.
