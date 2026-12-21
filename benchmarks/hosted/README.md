# Benchmark an optimized wheel on GitHub Actions

Choose **Actions → Performance benchmarks → Run workflow** on a reviewed
revision. The [workflow](../../.github/workflows/benchmarks.yml) is manual.
The existing CI smoke test still checks the harness on pull requests.

| Scope | Generated cases | Pinned projects fetched |
| --- | --- | --- |
| `synthetic` (default) | All four | None |
| `pilot` | All four | Click, attrs, dateutil, Build |
| `all` | All four | All 20 in the [manifest](../corpus/projects.toml) |

For example, after the workflow lands on the default branch, start the pilot
with the GitHub CLI.

```sh
gh workflow run benchmarks.yml --ref main -f scope=pilot
gh run list --workflow benchmarks.yml --limit 5
```

Each invocation builds one locked Rust release wheel with Maturin. All
measurement jobs verify its SHA-256 and use CPython 3.12.14. Each project gets
its own Ubuntu 24.04 VM. Serial pytest, pytest-xdist and the Burst pytest
plugin run **sequentially on that same VM**, rotating the starting engine
over seven rounds. Jobs for different projects can overlap. Plan for long
runs, especially with `all`. Up to five jobs run at once, with a 600-second
timeout per upstream pytest process and a 285-minute limit per matrix job.

## Read the Actions summary

- First call measures process launch to the earliest observed
  `pytest_runtest_call`. Wall time includes reporting, shutdown and output
  drain. The spread beside each median wall time is the median absolute
  deviation. Worker counts show executors with real calls and total workers
  started. Serial references and cache primes are excluded.
- The percentage uses the two median wall times. A negative value favors
  Burst. Rounds won counts strict Burst wins against xdist in paired rounds.
  The comparisons include probe overhead. Small differences can be noise.
- Recent history links up to five available earlier manual runs on `main`.
  It compares each workload's Burst/xdist median wall ratio when the manifest,
  round count, Python, selection, outcomes and recorded packages match.
  Project comparisons also require matching timezone inputs. A ratio
  increase of at least 10% against the latest match flags a possible
  regression for investigation. This threshold is advisory. Check the raw
  times for changes in xdist too. VM models and load can vary across runs.
- A failure, timeout, invalid trace or absent requested result fails the run.
  Other jobs still finish and the report preserves partial evidence. A
  validated serial fallback suppresses Burst timings. The [corpus scoring
  rules](../corpus/README.md#reading-the-report) keep all 20 projects in
  the denominator, including 16 missing in the pilot. Only validated
  parallel wins count toward 18/20. Generated cases never affect this score.

## Understand the workload

The [generated cases](scenarios.py) use the [benchmark dependencies](../requirements.txt)
and two CPUs. Each case checks generated IDs against serial collection,
then checks reports, outcomes, engine identity and real calls against an
independent serial run. All invocations launch fresh processes.

| Case | Measurement |
| --- | --- |
| `light` | 128 small items in eight files with work stealing |
| `skew` | The same shape with 20 ms of sleep per item in one file |
| `repeat` | [Four explicit files of unequal cost](../studies/loadfile_history/README.md) with loadfile scheduling. Each engine primes its own checkout once and reuses it. The extra Burst control disables history. |
| `one-file` | One explicit file, 16 calls and one active executor. Compare the default to [`--burst-auto-files`](../../docs/placement.md#automatic-workers-for-explicit-files) with real two-CPU detection. |

Other generated cases start each timed invocation in a fresh checkout.
The number of workers can change without improving elapsed time. Compare
the controls before attributing a gain to either optimization.

The real projects retain their own commands and plugins, with the
[corpus runner's](../corpus/README.md) engine selection flags and history
disabled. The [pinned dateutil workflow](https://github.com/dateutil/dateutil/blob/261e2913961865300032cf30df1d59f4f0ff6f1a/.github/workflows/validate.yml#L19-L48)
builds IANA 2024a from source. This job mounts precompiled 2024a zone files
read-only from a SHA-256-verified [tzdata 2024.1 wheel](https://pypi.org/project/tzdata/2024.1/).
It keeps the project's separately installed Python timezone package and
the runner's Asia/Tokyo local time. The worker VM's system files stay intact.

The workflow uses a fresh, disposable VM with a read-only repository
token and no persisted checkout credentials. Only the results job uses the
Actions API token for reading earlier summaries. No project receives that token.
An [AppArmor rule for user namespaces](https://documentation.ubuntu.com/security/security-features/privilege-restriction/apparmor/)
applies to a root-owned Bubblewrap launcher under `/opt`, outside the mounted
sandbox inputs. The VM-wide user namespace setting stays unchanged. The offline
host check must succeed before fetching. Project builds and tests run in
network-isolated namespaces. A failed sandbox never triggers a host retry.

## Inspect an individual run

Download the `performance-summary` artifact for the compact JSON, the
`benchmark-wheel` for the exact build and `records-*` for per-workload
evidence. Artifacts expire under the repository's retention policy. To
reproduce a pilot report on the same revision, use a new directory and
the run ID from the URL.

```sh
repo=$PWD
read -r -p "Pilot run ID? " run_id
mkdir -p "target/benchmark-$run_id"
cd "target/benchmark-$run_id"
gh run download "$run_id" -p 'records-*' -D raw
gh run download "$run_id" -n performance-summary -D original
python3 "$repo/benchmarks/hosted/dashboard.py" pilot "$(jq -r .wheel original/summary.json)"
```

The offline report needs Python 3.11+ and reproduces the current measurements.
Links to historical runs require earlier summaries in `history/<run-id>/summary.json`.
Project records are untrusted data. Inspect them as JSON. Never run commands
from an artifact. The workflow excludes raw logs and exception text from the
dashboard. When available, `failures.json` lists up to 12 test identifiers
from the last 8,000 bytes of a failing job's project log, without parameter
values or captured output.
