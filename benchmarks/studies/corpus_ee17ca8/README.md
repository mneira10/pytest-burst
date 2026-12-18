# Partial pytest-xdist comparison at `ee17ca8`

**The campaign stopped for sustained thermal throttling on the fifth
project.** On 18 December 2026, four projects completed three rounds
each. Burst beat xdist with matching outcomes on Click, was slower on
attrs and ran serially on dateutil and Build. The guard interrupted
Black during its first timed serial run. The remaining 15 projects
were never launched.

| Faster | Slower/tied | Fallback | Unsupported | Incomplete | Missing |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 1 | 2 | 0 | 1 | 15 |

With all 20 pins in the denominator, the score is **1 observed win
out of 20 (5%)**. The 90% goal requires 18 wins. Only Click and attrs
yielded parallel comparisons. There is no performance evidence for
either parallel engine on Black or the unattempted projects.

## Completed comparisons and fallbacks

Each timing cell shows **median first call / median wall time in
milliseconds** over three rounds. Both start at process launch. First call
uses the earliest call hook across executors. Wall time includes output
drain. Only a strictly lower median wall time with validated parallel
execution counts as faster.

Counts are per invocation. The workers column shows how many xdist / Burst
workers made calls in every round. Serial runs and fallbacks used the
controller with zero workers. A dash suppresses Burst timing for a fallback.

| Pin | Result | Selected | Calls | Workers | Serial | xdist | Burst |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| [click](data/click.json) | faster | 2,707 | 2,683 | 2 / 2 | 2,351.3 / 6,293.9 | 2,919.6 / 6,177.0 | 2,892.2 / 4,723.8 |
| [attrs](data/attrs.json) | slower/tied | 1,432 | 1,422 | 2 / 2 | 1,522.0 / 8,742.8 | 2,451.5 / 7,551.6 | 2,431.9 / 7,846.9 |
| [dateutil](data/dateutil.json) | fallback | 5,349 | 5,096 | 2 / 0 | 2,577.0 / 44,851.2 | 3,325.1 / 32,506.6 | — |
| [build](data/build.json) | fallback | 431 | 384 | 2 / 0 | 1,105.0 / 76,661.6 | 1,907.6 / 46,953.5 | — |

- **Click** had 23.5% lower median wall time with Burst. Burst switched to
  `loadfile` in all rounds. Its workers made 1,444 / 1,239 calls in the
  first round and 1,400 / 1,283 in each later round.
- **Attrs** had 3.9% higher median wall time with Burst despite a slightly
  earlier median first call. Burst switched to `loadfile` and split calls
  1,043 / 379 in every round. xdist split them 695 / 727. Call counts
  alone cannot establish the work each test required.
- **Dateutil and Build** each reported `pytest-cov options require regular pytest`
  in every Burst invocation. Dateutil requested `--cov-config=tox.ini`.
  Build requested a custom configuration, HTML output and per-test context.
  The [coverage checks](https://github.com/mneira10/pytest-burst/blob/ee17ca82d60719a3640c93d6f3b49f5a68c825e9/python/pytest_burst/_coverage.py#L43-L60)
  report the first obstacle. Other compatibility limits may still apply.

## Where the campaign stopped

[Black](data/black.json) selected 758 tests. Its serial reference finished
with 757 calls. During round 1 serial, the monitor recorded **23.845 seconds
of additional package throttle time in 60.003 seconds**, with a median
temperature of **99°C**. The guard sent SIGINT to the verified pytest
process group. Pytest exited with status 2 and the runner saved the native
incomplete record. No SIGTERM was needed. Neither xdist nor Burst started
on Black. There was no retry or subsequent project launch.

| Approximate elapsed seconds | 0 | 10 | 20 | 30 | 40 | 50 | 60 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Package temperature (°C) | 99 | 99 | 89 | 91 | 100 | 100 | 93 |
| Cumulative throttle increase (ms) | 0 | 620 | 4,051 | 7,043 | 10,451 | 18,251 | 23,845 |

The 15 missing pins were `networkx`, `datasette`, `mypy`, `pip-tools`,
`pipx`, `pip`, `fpdf2`, `pypdf`, `pillow`, `urllib3`, `geopandas`,
`sqlalchemy`, `dask`, `sanic` and `xarray`. They have no result files.
The scorer enumerates the full [pinned manifest](https://github.com/mneira10/pytest-burst/blob/ee17ca82d60719a3640c93d6f3b49f5a68c825e9/benchmarks/corpus/projects.toml).

## Cooling and signal handling

The table follows launch order. We waited at least three minutes after
each project before acquiring the shared lock for the next. Under the lock,
every launch required two package readings at or below 60°C at least
30 seconds apart with no increase in throttle time. The four gaps between
attempts were about 210 seconds each, including that check. We also
required 6 GiB available memory and 4 GiB free temporary space.

| Pin | Qualifying readings (°C) | Sampled peak (°C) | Throttle added (s) | Peak 60-second throttle increase (s) |
| --- | ---: | ---: | ---: | ---: |
| click | 51 → 50 | 89 | 0.000 | 0.000 |
| attrs | 56 → 48 | 85 | 0.000 | 0.000 |
| dateutil | 56 → 47 | 100 | 57.153 | 11.198 |
| build | 58 → 49 | 100 | 28.133 | 8.414 |
| black | 58 → 49 | 100 | 32.665 | 23.845 |

A separate monitor sampled the host's `x86_pkg_temp` sensor and CPU 2's
cumulative package throttle time every ten seconds. Totals span the final
cool reading through exit or the thermal stop, including preparation and
pauses. The guard stopped the campaign if any of these conditions held.

- The last seven readings spanned about a minute with at least 20 seconds
  of added throttle time and a median temperature of at least 95°C.
- At least 30 seconds of throttle time accrued in that window at any temperature.
- Three consecutive readings reached at least 100°C, spanning about 20 seconds.

Sensor failure, a decreasing counter or a sampling gap over 12 seconds
would also stop the campaign. Samples can miss brief temperature peaks.
The counter covers the shared package. It cannot attribute heat to a
particular process or engine.

We tested the guard with local fixtures, including a sensor failure and
both signal paths. The runner stayed in the foreground. The monitor checked
that SIGINT and SIGQUIT were neither blocked nor ignored on the runner,
measurement process and each observed pytest launch. These checks cover
startup, and tests can later change handlers. The guard checked the runner
ancestry, campaign directory, pin, exact commands, process IDs, start times
and isolated session and group before signalling. It would recheck the
same identity before escalating to SIGTERM after five seconds.

## What changed since the previous study

All five selection hashes matched the [previous campaign](../corpus_c3c51a4/README.md).
Click, attrs and Black also matched its serial outcome hashes. Dateutil
and Build previously stopped at failing serial references. Both now
completed with matching outcomes across engines, including the fallbacks.
The sandbox used a named non-UTC timezone, and Build had a verified
three-wheel directory for offline nested installs. The previous campaign
could inherit ignored interrupts from a background shell and had no
intra-project cooldown.

The wheel, harness and launch conditions changed together. These results
cannot isolate the effect of any individual change. The small sample,
shared load, potentially warm caches and thermal limits also prevent a
claim of repeatable speedup. No earlier timings enter this score.

## Measurement and validation

The [source and harness](https://github.com/mneira10/pytest-burst/tree/ee17ca82d60719a3640c93d6f3b49f5a68c825e9)
were frozen at `ee17ca8`. We built one wheel offline from a clean checkout,
verified its installed files and ran `uv pip check`. All 104 offline
harness tests passed. The [campaign record](data/campaign.json) includes
SHA-256 hashes of the manifest, wheel and sandbox timezone file.

The shared Linux x86-64 laptop had 16 logical CPUs. The host used CPython
3.12.14, Rust 1.100.1, uv 0.12.10 and Bubblewrap 0.12.0. Each attempt held
the lock and used `taskset -c 2-5`. Power and fan settings stayed unchanged.
All five environments used pytest 9.2.0, pytest-xdist 3.9.0 and pytest-burst
0.1.0.

The [local runner](https://github.com/mneira10/pytest-burst/blob/ee17ca82d60719a3640c93d6f3b49f5a68c825e9/benchmarks/corpus/README.md)
ran one pin at a time with `--fetch`, the same wheel and
`--repeats 3 --timeout 600 --cooldown 60`. Only the fetch namespace had
network access. It checked the upstream revision and worker option and
installed binary wheels with a 2026-12-17 00:00 UTC upload cutoff.
Transitive dependencies lack a full hash lock. Build and preparation
ran offline. Each pytest invocation used a fresh writable source copy
and a read-only prepared environment. Bubblewrap supplied a private
home, Asia/Tokyo local time and umask `0022`. The host used `0077`.

The runner preserved upstream selections, addopts and plugin discovery.
All five attempted jobs requested automatic worker counts, set to two
with `PYTEST_XDIST_AUTO_NUM_WORKERS`. Serial disabled Burst and appended
`-n 0`. xdist disabled Burst. Burst ran via pytest with xdist and its
loop-on-fail plugin disabled. Scheduler defaults can differ. History was
off. Upstream test settings could request their own reruns.

Serial collection and a serial reference preceded the timed rounds.
The starting engine rotated each round. The 600-second timeout applied
to each pytest invocation. The harness waited 60 seconds before the
reference and each timed invocation, ten pauses per completed project.
These pauses fell outside the clocks and timeouts.

The probe checked selected node IDs, setup, calls, subtests, skips,
xfail/XPASS, teardown, engine identity, workers and controller reports.
Each requested parallel worker had to make calls. Non-engine pytest entry
points had to match at session start. The checks cannot establish CPU
overlap or equivalence of late plugin registration, fixture lifetimes,
side effects or coverage files.

We checked the five revisions, campaign settings and all 41 validated
executions (five references and 36 timed runs) for matching commands,
plugins, hashes, worker identities, calls and timing order. We checked the
interrupted row separately. The [reviewed JSON](data/) preserves the
original values. Logs and per-test traces are excluded.

## Score the saved evidence offline

Use Bash at the repository root with the pinned commit, uv and CPython
3.12.14 available locally. Extracting the original harness keeps later
changes to the scorer or manifest out of the comparison. This replay
requires no project fetches, wheel builds or test execution. Its output
matched the final private runner report byte for byte.

```bash
base=ee17ca82d60719a3640c93d6f3b49f5a68c825e9
study=$PWD/benchmarks/studies/corpus_ee17ca8
src=$(mktemp -d)
git archive "$base" benchmarks | tar -x -C "$src"
runner="$src/benchmarks/corpus/local.py"
uv run --offline --no-project --python 3.12.14 python "$runner" report "$study/data"
```
