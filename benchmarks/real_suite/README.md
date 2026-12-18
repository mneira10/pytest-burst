# Timing an existing pytest suite

For the roadmap comparison across pinned upstream projects, use the
[isolated local corpus](../corpus/README.md). It preserves project plugin
discovery and keeps failed, fallback and missing projects in the total.

This opt-in check measures launch to first setup and launch to exit for one
unchanged selection. All commands run in the current checkout and can have
the usual test side effects. The example below uses only pytest-burst's own
public tests. The generated suites and their results are independent.

## Reproduce the sample

Use a clean checkout with the runtime and tests at `2610f88`, this directory,
stable Rust and uv. The commands below use a fresh virtual environment and
an empty wheel output directory. Run from the repository root in Bash.

```sh
uv venv --python 3.12.14 .venv
uv build --wheel
uv pip install --python .venv/bin/python -r benchmarks/requirements.txt dist/*.whl
uv pip check --python .venv/bin/python
.venv/bin/python -m pytest -q benchmarks/real_suite

taskset -c 0-3 .venv/bin/python benchmarks/real_suite/run.py \
    --workers 2 --repeats 4 --timeout 120 --contention shared \
    --nested-pytest -k 'not test_installed_entry_points' tests \
    --output benchmarks/real_suite/results/public.json
```

Check for an optimized `release` build. Use the environment's Python directly
to avoid replacing the wheel with an editable install. The harness checks
that the installed distribution owns the native executable. On platforms
without `taskset`, omit that prefix and record the scheduling conditions.
On Windows use the virtual environment's `Scripts/python.exe`.

For a short check, replace `tests` and the `-k` expression with
`tests/integration/test_controller.py` and use `--repeats 1` and a new output
file. Paths, node IDs, `-k` and `-m` are supported. Use a checkout with stable
selection and no automatic distribution options. Empty selections, repeated
node IDs (ambiguous to the execution probe), nonzero exits and runs with
no test calls are rejected.

## What runs

| Engine | Command before common arguments | Explicit plugin besides the probe |
| --- | --- | --- |
| serial | `pytest` | none |
| xdist | `pytest -n auto --dist=worksteal` | `xdist.plugin` |
| burst-pytest | `pytest -n auto --dist=worksteal` | `pytest_burst.plugin` |
| burst | `burst -n auto --dist=worksteal` | native CLI loads Burst |

The runner reuses the [benchmark launcher](../bench.py), pins
`PYTEST_XDIST_AUTO_NUM_WORKERS`, disables plugin autoload and passes identical
selectors to each command. Every invocation gets a fresh home, temporary
directory, probe and pytest cache. The checkout, Python bytecode, installed
packages and OS caches may be warm. Each round runs the four commands
sequentially and rotates the first engine by one. There are two additional
serial invocations before sampling. The timeout in seconds applies separately
to each invocation. A timeout or invalid run aborts the series with exit 1
and an inconclusive result. No failed test is retried by the harness.

The [probe adapter](probe.py) uses the [shared probe](../probe/burst_bench_probe.py)
and the same four execution hooks. It reads the selected items without
registering a collection hook. Each executor removes the benchmark's plugin,
probe path, worker override and trace settings after opening the trace.
`--nested-pytest` also clears the outer worker identity before these tests
launch child pytest processes. It is intended for suites like this one that
do not consume the outer worker environment or depend on its identity
fixtures. Controllers retain their launch settings through dispatch. On a
serial fallback the settings are cleared at first setup. Avoid suites that
launch nested pytest during early plugin loading or fallback collection.

## Which results count

1. Serial `--collect-only` records the selected node IDs after deselection.
   A separate serial execution must collect exactly that multiset. Both
   invocations are excluded from the timing summary.
2. Every xdist worker, even an idle one, must collect the complete selection.
   The same check applies to parallel Burst runs with distinct node IDs from
   the same file. The harness detects those requests from the original targets
   and checks that each file runs on one worker. Streaming Burst workers
   replace their item lists per file and must execute their own selections.
   The adapter reads each list after execution so a transferred suffix
   counts only on its recipient. It reads idle workers' lists at cleanup.
   The harness checks worker IDs, engine identity, selection counts and
   the controller's selected count against the serial run.
3. Per node, the local trace must show setup, one call hook, a call report
   and teardown in order. Skipped setup has no call. The controller's
   forwarded reports must agree independently, including for native Burst.
   Every sample must match the serial phase outcomes, distinguishing skips,
   xfails and XPASS. For pytest 9's built-in subtests the probe compares
   the number and order of subtest outcomes within each parent call. It
   counts the parent once and rejects duplicate parent reports. It does
   not compare subtest messages or parameters. Test order may differ.
   In the corpus, pytest-rerunfailures can delay all phase reports for a
   marked test. The adapter identifies a passed setup on attempt zero.
   The reader accepts it immediately after that test's single call hook.
   Actual retries, missing reports and duplicate calls fail validation.
   The probe observes pytest's call hook and cannot inspect arbitrary code
   inside a test.
4. A Burst fallback diagnostic must coincide with a validated local execution
   and zero worker traces. Such rows are marked `fallback`. Even one suppresses
   that engine's timing summary for the series. Missing worker evidence alone
   fails validation. Worker counts include idle workers, while
   `active_executors` counts processes that entered setup.

The parent starts a monotonic clock immediately before launch and stops it
after exit and output drain. The earliest observed setup hook in an executor
determines `first_setup_ns`, before fixture setup. `exit_ns` includes startup,
collection, probe overhead, nested runs, reporting and shutdown. Trace
validation happens afterwards. Neither metric proves collection overlap.

Use a new file under ignored `results/`. The JSON contains allowlisted machine
details, hashes of selectors, selection and phase outcomes, an excluded serial
reference, ordered samples and per-engine medians and nearest-rank p95s.
`load1` is the host-wide one-minute load average before launch where available.
Temporary traces and captured output are discarded. Reproduce failures with
the same selectors locally. Review any results before sharing. The runner
flags shared or unknown contention and fewer than 30 samples per command as
inconclusive. A validated series still requires interpretation.

## Public sample

The [sample](sample.json) uses the release wheel and tests from `2610f88`.
Running `tests/packaging/test_wheel.py::test_installed_entry_points` alone
passed under serial, xdist and the Burst pytest plugin. Native `burst` exited
1 because the test asserts that the outer plugin manager has no plugin
registered as `burst`. The native launcher explicitly loads that name. The
same keyword exclusion above retained 161 of 162 tests for every timed command,
including the two packaging command tests. These tests exercise subprocesses,
nested pytest, intentional failure handling and synchronization waits. The
outer worker count does not cap their child processes.

All 16 samples matched the 161 passing serial calls and their reports.
Both workers entered setup on every parallel run. There were no fallbacks.
The host was a shared Linux x86-64 machine with an Intel Core i9-9880H,
16 logical CPUs and affinity restricted to 0–3. Other builds and tests were
active. The host load average at launch ranged from 3.53 to 13.26.

| Engine | Samples | Median first setup | p95 first setup | Median elapsed | p95 elapsed |
| --- | ---: | ---: | ---: | ---: | ---: |
| serial | 4 | 228.7 ms | 708.3 ms | 65.97 s | 100.75 s |
| xdist | 4 | 399.2 ms | 477.4 ms | 36.93 s | 49.91 s |
| burst-pytest | 4 | 549.2 ms | 970.3 ms | 51.14 s | 67.73 s |
| burst | 4 | 421.2 ms | 523.2 ms | 38.86 s | 65.39 s |

**Inconclusive.** All three parallel commands had lower median elapsed times
than serial. Neither Burst entry point improved on xdist's median elapsed or
first-setup time. The native and plugin commands use the same scheduler, yet
their individual timings varied substantially. With changing contention and
only four samples per engine, p95 is simply the maximum. These measurements
do not establish a repeatable advantage or isolate the cost of either entry
point.
