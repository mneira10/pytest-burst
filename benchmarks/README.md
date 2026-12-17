# Measuring time to first setup

Run the benchmarks from the repository root with Python 3.10 or newer. The
generator, runner and tests need no project build. Use a dedicated environment
so every engine gets the same interpreter and dependencies.

```sh
uv venv --python 3.12.14 benchmarks/.venv
uv pip sync --python benchmarks/.venv/bin/python benchmarks/requirements.txt
. benchmarks/.venv/bin/activate
python -m pytest -q benchmarks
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

**Burst is provisional.** Both cold commands require an installed
`pytest-burst` build. When available, install a specific build into the same
environment and pass `--engines serial xdist burst-pytest burst`. Workers
must honor the count override, expose xdist-compatible identities, load
the probe and emit pytest reports. Missing evidence aborts the run. A native
process without a Python controller can only be checked through worker
reports and its exit status. Confirm the build uses these isolated state
locations and check for collection fallback before attributing results to
early execution. The probe itself could cause a conservative fallback.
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
