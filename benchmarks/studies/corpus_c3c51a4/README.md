# Local pytest-xdist corpus at `c3c51a4`

**Burst finished faster than xdist with matching outcomes on 1 of 20 pins
(5%).** The 90% goal requires 18 wins. Click was faster and attrs was slower.
SQLAlchemy and Datasette completed through serial fallback. All 20 pins
passed collection. Of the 16 incomplete attempts, nine serial references
exited nonzero, four hit the harness timeout and three projects were
interrupted during the first Burst invocation because of CPU throttling.

| Faster | Slower/tied | Fallback | Unsupported | Incomplete | Missing |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 1 | 2 | 0 | 16 | 0 |

## Completed rounds

Each timing cell is **median first call / median wall time in milliseconds**
over three rounds. Both start at process launch. First call uses the
earliest call hook across executors. Wall time includes output drain.
Only a strictly lower median wall time with validated parallel execution
counts as faster. Counts are per invocation. The workers column shows
how many xdist / Burst workers made calls in every round. Serial runs
execute on the controller. A dash suppresses Burst timings for a fallback.

| Pin | Result | Selected | Calls | Workers | Serial | xdist | Burst |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| [attrs](data/attrs.json) | slower/tied | 1,432 | 1,422 | 2 / 2 | 1,693.9 / 9,609.5 | 2,559.9 / 7,708.8 | 2,623.8 / 8,153.6 |
| [click](data/click.json) | faster | 2,707 | 2,683 | 2 / 2 | 2,518.8 / 6,445.8 | 3,004.7 / 6,301.8 | 2,974.5 / 4,815.8 |
| [datasette](data/datasette.json) | fallback | 5,529 | 5,167 | 2 / 0 | 7,079.1 / 222,449.9 | 8,948.1 / 125,927.0 | — |
| [sqlalchemy](data/sqlalchemy.json) | fallback | 1,211 | 1,203 | 4 / 0 | 1,527.6 / 6,015.3 | 2,786.4 / 4,742.3 | — |

* **Click** had 23.6% lower median wall time with Burst. Burst switched
  to `loadfile` in every round and its workers made 1,400 and 1,283 calls.
* **Attrs** ran in parallel after falling back in the
  [previous study](../corpus_f925c41/). Its selection and outcome hashes
  still match. Burst switched to `loadfile` and the call split was
  1,043 / 379 each round, against 695 / 727 for xdist. Burst's median
  wall time was 5.8% higher. Call counts alone do not measure work per test.
* **SQLAlchemy** fell back for `--maxfail` each round. **Datasette** passed
  the serial reference in 220.8 s and then fell back each round for its
  unrecognized `datasette` plugin (`datasette._pytest_plugin`). Both ran
  all Burst calls on the controller. A fallback explains the first
  reported obstacle. It cannot establish whether other plugins, hooks
  or options would permit parallel execution.

## Where attempts stopped

The runner stopped each project at its first unsuccessful stage. Counts
below are from serial collection. The failure summaries come from the
status records and the retained tail of local pytest output. For timeouts,
the last visible progress can lag execution and cannot identify the cause.
An interrupted attempt stays incomplete even when the log contains a
fallback diagnostic.

| Pin | Selected | Last stage and evidence |
| --- | ---: | --- |
| [black](data/black.json) | 758 | Reference and round 1 serial and xdist matched 757 calls. Both xdist workers made calls (357 and 400). Burst reported an unknown `platformdirs` plugin (`platformdirs.pytest_plugin`, 4.15.1). A thermal interrupt during that invocation caused exit 2. The fallback never completed validation. |
| [dateutil](data/dateutil.json) | 5,349 | The build produced `4.0.1.dev2+g261e29139`. Reference exited 1. A local-time lookup using `:/etc/localtime` returned `None` and another test expected `tzlocal` for the UTC abbreviation but got `tzutc`. |
| [pipx](data/pipx.json) | 3,722 | The build succeeded. Reference exited 1 with 3,678 errors and 44 skips. The captured tail lists affected tests but lacks a complete exception explaining the errors. |
| [sanic](data/sanic.json) | 1,935 | Collection succeeded. Reference exited 1 with 22 failures, including HTTP/3, daemon users and groups, WebSocket subprotocols, signals, TLS and worker startup. |
| [pip](data/pip.json) | 2,229 | Reference exited 1 with 17 failures and three errors, including failed requests and blocked sockets. The previous wheel file-mode failures were absent from the summary. |
| [pillow](data/pillow.json) | 6,467 | Reference exited 1. Five Wayland clipboard tests failed in ImageGrab. |
| [geopandas](data/geopandas.json) | 2,586 | Reference exited 1. Name resolution failed for three file URL tests in the offline sandbox. |
| [networkx](data/networkx.json) | 9,883 | Reference and round 1 serial and xdist matched 9,650 calls. Both xdist workers made calls (3,189 and 6,461). Burst reported a `--pyargs` fallback before a thermal stop in round 1 (status −15). |
| [build](data/build.json) | 431 | Reference exited 1 after 387 s. Pytest reported 21 failures including subtests and 20 in-suite reruns. A nested pip install could not resolve PyPI to install `tomli`. |
| [pip-tools](data/pip-tools.json) | 1,079 | Reference timed out. Output reached 42% with failures and errors in CLI compilation tests. |
| [urllib3](data/urllib3.json) | 3,050 | Reference timed out. Output reached 96% with failures and errors in dummy-server socket closing tests. |
| [pypdf](data/pypdf.json) | 3,151 | Reference timed out. The last visible progress was 19% in annotation tests. |
| [fpdf2](data/fpdf2.json) | 3,296 | Reference exited 1 after 277 s. Two remote resource lookups failed at name resolution. Six table extraction tests could not find Java. |
| [dask](data/dask.json) | 1,309 | Reference exited 1 after 411 s. A pytest timeout dump showed `test_threaded.py::test_interrupt` waiting in `queue.get()`. The project sets a 300 s thread timeout. See the signal caveat below. |
| [mypy](data/mypy.json) | 15,248 | Reference timed out. The last percentage shown was 57%, followed by progress in daemon tests. |
| [xarray](data/xarray.json) | 18,881 | Reference and round 1 serial and xdist matched 8,061 calls. All four xdist workers made calls (2,108, 1,545, 2,233 and 2,175). Burst reported an unknown `accept` plugin (`pytest_accept`, 0.3.1) before a thermal stop in round 1 (status −15). |

## Thermal limits

Shared load, potentially warm caches and thermal throttling limit these
three-round comparisons. One-minute host load at launch ranged from
0.11 to 2.89. Package temperature samples reached 100°C.
Throttling counters rose during both attrs and Click, even with the
affinity limit. The measurements cannot establish a repeatable speedup
or attribute a small timing difference to the scheduler alone.

We checked temperature before acquiring the lock for attrs and under
the lock for later pins. Host samples showed more than 17 GiB of available
memory and 9.5 GiB of free space on the temporary filesystem. We
left more than three minutes of rest after NetworkX, Datasette and mypy.
Starting with build, each launch required two package readings at or
below 60°C at least 30 seconds apart with no increase in package throttle
time. These breaks were outside the runner. We kept host power settings
and timeouts fixed, with no pauses inside a run or retries of interrupted
jobs.

The following external stops protected the shared laptop. The table shows
seven package temperatures sampled about 10 seconds apart and the increase
in the kernel's cumulative package throttle time over the same minute.
After Black we used a stop rule of at least 30 additional seconds throttled
and a majority of readings at or above 96°C. These are host observations.
The windows can span consecutive pytest invocations and cannot establish
which engine caused the heat.

| Pin | Package readings (°C) | Throttle time added (s) | Interrupted invocation |
| --- | --- | ---: | --- |
| Black | 100, 100, 96, 98, 98, 72, 100 | 33.895 | Round 1 Burst, SIGINT |
| NetworkX | 97, 100, 99, 100, 99, 99, 96 | 32.080 | Round 1 Burst, SIGINT then SIGTERM |
| xarray | 99, 97, 99, 79, 100, 87, 99 | 31.046 | Round 1 Burst, SIGINT then SIGTERM |

### Signal handling

The monitoring shell ran the locked runner in the background to sample
host temperatures. In noninteractive Bash this can leave SIGINT and SIGQUIT
ignored. We observed ignored SIGINT in the live mypy measurement process
and its pytest child, and in NetworkX's interrupted pytest process. This
can affect tests of interrupt handling and the harness's graceful timeout
path. We did not observe Dask's signal disposition directly. Its
[project timeout](https://github.com/dask/dask/blob/b1e40047e49b0153ed2273a0614e5d418879ed50/pyproject.toml#L191-L198)
fired before the harness limit, and the evidence cannot establish the
cause of the wait. For a future campaign, keep the runner in the foreground
and background only the observer, or explicitly reset SIGINT and SIGQUIT
before launching the runner.

## What changed since the first campaign

The [first study](../corpus_f925c41/) at `f925c41` found one win (Click),
three serial fallbacks and 16 incomplete attempts. Both campaigns used
the same upstream commits, commands and requested worker counts. We built
a new wheel and ran each attempt from scratch here. All 17 pins with
a previous selection hash matched it again. All four pins with
previously validated outcomes (attrs, Click, NetworkX and SQLAlchemy)
matched the earlier serial outcome hashes. Neither the old timings nor
the separate diagnostic runs enter this score.

* This campaign allows 600 seconds per pytest invocation, up from 120.
  Nine previous serial references hit the old limit. Reaching a later
  stage with more time does not establish a performance improvement.
  Four of the nine timed out again, three exited nonzero, Datasette
  completed via fallback and xarray reached the first Burst invocation.
* Three [recipes](https://github.com/mneira10/pytest-burst/blob/c3c51a4290944d33af4373a7dac1b7942cb4ee5b/benchmarks/corpus/projects.toml)
  changed. Dateutil fetches history for version calculation, pipx adds
  `python-sbom==0.6.0` for its build backend and Sanic pins
  `websockets==16.1.1`. The runner now sets umask `0022` in all three
  sandbox phases. Previously 19 jobs inherited `0077` and Click's mask
  was unrecorded. File permission tests can depend on this difference.
* The [probe and validator](https://github.com/mneira10/pytest-burst/tree/c3c51a4290944d33af4373a7dac1b7942cb4ee5b/benchmarks/real_suite)
  now distinguish pytest 9 subtest reports from repeated parent calls.
  The runner also retains a bounded tail of pytest output on timeouts.
  The wheel, harness and environment changed together, so the two studies
  cannot isolate the effect of a particular fix.

## Measurement

The [source and harness](https://github.com/mneira10/pytest-burst/tree/c3c51a4290944d33af4373a7dac1b7942cb4ee5b)
were frozen at `c3c51a4` for the 18 December 2026 campaign. The
[campaign record](data/campaign.json) contains the wheel and manifest
SHA-256 hashes. The wheel came from a
clean checkout with Rust 1.100.1 and uv 0.12.10. The host used CPython
3.12.14, Bubblewrap 0.12.0 and Linux x86-64 on a shared Core i9-9880H
laptop with 16 logical CPUs. Affinity was 2–5. Each project ran alone
under a shared lock. Only the fetch sandbox had network access. We
verified umask `0022` in the fetch, build and measurement namespaces.
Host output used `0077` and stayed outside the sandbox. All measured
environments used pytest 9.2.0 and xdist 3.9.0 except mypy (9.1.1 and
3.8.0).

The runner preserved upstream options, addopts, plugin discovery and
explicit counts (Sanic 3, SQLAlchemy and xarray 4). Automatic counts were
two. The serial reference disabled Burst and set `-n 0`. xdist disabled
Burst. Burst ran through pytest with xdist and its loop-on-fail plugin
disabled. Schedulers can differ. History was off and caches could be warm.
Each pin had one campaign attempt. The runner retained any reruns
requested by the upstream test configuration.

A serial collection and reference execution preceded the rotating
three-engine rounds. The probe checked selected node IDs, setup, calls,
subtests, skips, xfail/XPASS, teardown, controller reports, worker counts
and engine identity. All requested parallel workers had to make calls.
Non-engine entry points were compared at session start. Late plugin
registration, fixture lifetimes, side effects and coverage artifacts can
still differ. Hook timestamps cannot establish CPU overlap. The reviewed
[JSON](data/) retains the available inputs, package versions, plugin lists,
hashes, timings, worker calls and failures. Logs and per-test traces are
excluded. This convenience sample describes these jobs on this machine.

We checked the campaign and revisions for all 20 pins. For all 49
validated executions (seven references and 42 timed runs), we checked
the commands, plugins, hashes, worker identities, call totals and timing
order, including the completed rows from interrupted projects. The
offline report from the reviewed JSON matched the original runner output.

## Score the saved data offline

Use Bash at the repository root with the pinned commit and CPython 3.12.14
available locally. Extract the original harness so future changes to the
manifest or scoring code cannot affect the report.

```bash
base=c3c51a4290944d33af4373a7dac1b7942cb4ee5b
study=$PWD/benchmarks/studies/corpus_c3c51a4
src=$(mktemp -d)
git archive "$base" benchmarks | tar -x -C "$src"
runner="$src/benchmarks/corpus/local.py"
uv run --offline --no-project --python 3.12.14 python "$runner" report "$study/data"
```

## Repeat locally

Review the pinned [setup, isolation and resource requirements](https://github.com/mneira10/pytest-burst/blob/c3c51a4290944d33af4373a7dac1b7942cb4ee5b/benchmarks/corpus/README.md).
Use a clean checkout of `$base` on Linux and a fresh output directory.
The local build and checks used cached dependencies in offline mode.
Rebuilds can produce different wheel bytes. Dependency resolution uses a
2026-12-17 00:00 UTC cutoff but transitive wheels lack a hash lock.

```bash
umask 077
out=$(mktemp -d)
uv venv --offline --python 3.12.14 "$out/venv"
source "$out/venv/bin/activate"
CARGO_BUILD_JOBS=1 CARGO_NET_OFFLINE=true uv build --offline \
    --python 3.12.14 --wheel --out-dir "$out/wheel"
wheel=("$out"/wheel/*.whl)
sha256sum "${wheel[0]}" benchmarks/corpus/projects.toml
uv pip install --offline -r benchmarks/requirements.txt "${wheel[0]}"
uv pip check --offline
taskset -c 2-5 python -m pytest -q benchmarks/corpus benchmarks/real_suite
runner=benchmarks/corpus/local.py
run_pin() {
    flock /tmp/pytest-burst-start-88782d15.lock taskset -c 2-5 python "$runner" \
        run "$out/data" "$1" --fetch --wheel "${wheel[0]}" --repeats 3 --timeout 600
}
```

Run one pin at a time, for example `run_pin attrs`. This form keeps
pytest in the foreground. To reproduce the signal inheritance of this
study, use `run_pin attrs & pid=$!` followed by `wait "$pid"` in
noninteractive Bash with job control off. Choose one form for a fresh
campaign. Keep host monitoring separate, apply the thermal safeguards
above and allow the machine to cool. A nonzero exit can indicate a
recorded failure. Inspect it before moving to the next distinct pin.

The launch order was attrs, click, black, sqlalchemy, dateutil, pipx,
sanic, pip, pillow, geopandas, networkx, build, pip-tools, urllib3, pypdf,
fpdf2, datasette, dask, mypy and xarray. Score the new directory with
`python "$runner" report "$out/data"`.
