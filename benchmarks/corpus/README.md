# Local pytest-xdist corpus

The [manifest](projects.toml) fixes one parallel pytest invocation per
repository. Each entry names the Git commit, upstream command source and
lines, dependencies and scope. Run `list` to print the commands and permanent
source links. The 20 projects cover CLI tools, packaging, document and image
processing, HTTP, databases, type checking, graph algorithms and data science.
They form a convenience sample. Results describe these jobs on one machine.

## Start locally

Use Linux with unprivileged user namespaces, Bubblewrap (`bwrap`), Git, uv,
tzdata, a system CA bundle and a trusted Python installation. The example uses
uv-managed CPython 3.12.14, stable Rust and a fresh wheel directory. Some
projects need a compiler, headers, fonts or other system tools under
`/usr`. Check the manifest notes first. Run these commands in Bash from the
repository root.

```bash
uv venv --python 3.12.14 benchmarks/.venv
. benchmarks/.venv/bin/activate
CARGO_BUILD_JOBS=2 uv build --wheel --out-dir target/corpus-wheel
uv pip install -r benchmarks/requirements.txt target/corpus-wheel/*.whl
uv pip check
python -m pytest -q benchmarks/corpus benchmarks/real_suite
runner=benchmarks/corpus/local.py
python "$runner" list
```

The tests use local fixtures. Neither listing nor reporting fetches projects.

### Check a candidate machine offline

Use the same interpreter, trusted wheel and CPU affinity you plan to use
for the campaign. Substitute CPU IDs available on the machine.

```bash
taskset -c 0-3 python benchmarks/corpus/check_host.py --wheel target/corpus-wheel/*.whl
```

The check prints the wheel and manifest hashes. It runs Git and uv in
the offline build sandbox, installs the wheel without dependencies into
a disposable environment and checks the read-only measurement mounts,
interpreter, launcher permissions, signals and timezone. It never fetches
projects, imports the wheel or creates results. A failed sandbox probe
exits nonzero. Python version differences, fewer than four allowed CPUs
and a missing sandbox JRE produce warnings.

This short check cannot establish sustained cooling, network access or
project dependency availability. Monitor temperature and throttling
separately during the run. A pause between invocations cannot cool the
machine during a long test. Start a **fresh** campaign on a different
host and keep any interrupted study intact.

### Opt in to a run

For an isolated smoke run, provide a new results directory, a project
name, the wheel and `--fetch`.

```bash
out=benchmarks/corpus/results
python "$runner" run "$out/smoke" click --fetch --wheel target/corpus-wheel/*.whl --repeats 1
python "$runner" report "$out/smoke"
```

Use a quiet machine and fixed CPU affinity for a comparison. Allow at least
four CPUs for the fixed worker counts. Use the same settings and machine
when appending distinct projects to a directory. A project runs at most
once per directory. Use a separate directory to repeat a campaign.

```bash
taskset -c 0-3 python "$runner" run "$out/study" click attrs --fetch --wheel target/corpus-wheel/*.whl
taskset -c 0-3 python "$runner" run "$out/study" dateutil --fetch --wheel target/corpus-wheel/*.whl
python "$runner" report "$out/study"
```

Use `all` instead of names in a **new** directory only after reviewing all
recipes. Large suites can take hours. Projects run sequentially. Each has
a fresh checkout and venv that are discarded after measurement. Fetch and
build each time out after ten minutes. `--timeout` defaults to 180 seconds
per pytest process tree. Allow more for slow suites. A failed invocation
stops that project without retry, preserves partial evidence, and makes the
run command exit nonzero after processing the remaining projects. A valid
serial fallback is a completed measurement.

For a dateutil-only run, `--dateutil-tzdata PATH` accepts the pinned
`tzdata-2024.1-py2.py3-none-any.whl` used in the [hosted pilot](../hosted/README.md).
The runner verifies its SHA-256 and mounts only timezone data at
`/usr/share/zoneinfo` inside Bubblewrap. This supplies upstream's system
IANA version while keeping the installed Python dependency independent.
Use a fresh results directory. The campaign records the archive and local
timezone hashes. Without this option every project uses host timezone data.

### Launch conditions

Noninteractive Bash can start background jobs with SIGINT and SIGQUIT
ignored. Before launching Bubblewrap, `run` restores Python's interrupt
handler for ignored SIGINT and the default action for ignored SIGQUIT.
This keeps Ctrl+C cancellation and the timeout handler's initial SIGINT
available to pytest. Custom handlers and the calling shell are unchanged.
The tests check both foreground and background launches with disposable
children. The namespace checks need usable Bubblewrap and uv.

All phases use the public `/usr/share/zoneinfo/Asia/Tokyo` file via a
sandbox-only `/etc/localtime` symlink. This gives local-time tests a
non-UTC zone with a named abbreviation (JST). The host's `/etc/localtime`
and `TZ` stay private. The runner records the zone, its SHA-256 digest
and the signal policy in `campaign.json`. Use a fresh results directory
if the zone data changes. Reporting existing results needs no tzdata.

Before fetching fpdf2 the runner probes `java -version` in the offline
namespace. Table extraction needs a JRE that works there. A host
`/usr/bin/java` link through `/etc/alternatives` can be broken inside
the sandbox. Use a benchmark image with a Java launcher and runtime
under `/usr`. Check `java_available` in `fpdf2.json` and the adjacent
log for diagnostics. A failed probe warns and keeps the full attempt.
Remote resources can still fail offline.

## What the runner executes

* The fetch namespace has network access. Git checks out the full SHA and
  the runner verifies the checkout and looks for a worker option at the
  cited lines. uv installs only binary wheels with an upload cutoff of
  2026-12-17 00:00 UTC. The recipe includes the pinned project's build and
  runtime requirements, plus the specified dependency group, extras,
  requirements file or additional packages. Jobs without a requirements
  file use pytest 9.2.0 and xdist 3.9.0. The cutoff and recorded versions
  help reproduce resolution. Transitive dependencies lack a hash lock.
* Build creates empty environments during its tests. Its recipe also fetches
  three wheels from PyPI for offline pip and uv installs. The runner checks
  their names and SHA-256 digests against `[build.wheelhouse]` at fetch and
  again after building the checkout. The backend stays in an isolated build
  environment. All three engines use the same read-only wheel directory
  with package indexes disabled. Other recipes keep their usual settings.
* Separate network namespaces isolate the offline project build and tests.
  The runner installs the checkout without fetching dependencies, runs
  `uv pip check` and any listed local preparation, then mounts the prepared
  tree and venv read-only. It copies the working files (excluding Git
  metadata) to a fresh writable tree before each clock starts.
* Bubblewrap clears the environment and uses a private home, temporary
  directory, devices and process namespace. Each sandbox starts with umask
  `0022` so the host's file creation mask does not affect permission tests.
  The runner records this setting in `campaign.json`. Host logs and results
  retain your own umask. The sandbox exposes the system software
  tree, base interpreter, uv, explicit harness inputs and disposable work
  directory. No host home, credential agents, host pytest configuration or
  results directory is mounted. There is no unsandboxed retry. Use a
  disposable VM for stronger separation. These processes share the kernel
  and can consume CPU, memory and disk. Logs and output are untrusted.
* These are local pytest commands with tox paths and variables expanded.
  They retain project addopts, marker filters, entry-point discovery,
  coverage and other pytest options. Environment provisioning differs from
  upstream CI. External services, downloads, submodules and CI-built assets
  can be unavailable. Treat the resulting failures as evidence of a blocked
  comparison. Do not remove tests or disable plugins to improve the score.

## Pausing between pytest launches

Add `--cooldown SECONDS` to `run` for a fixed pause within each project.
Use a nonnegative whole number of seconds (default `0`). For example,
this adds ten 30-second pauses to a complete three-round run.

```bash
python "$runner" run "$out/rested" click --fetch --wheel target/corpus-wheel/*.whl --cooldown 30
```

The runner pauses before the serial reference and every timed invocation,
including the first in each round. Pauses precede load sampling and count
toward neither the measured time nor `--timeout`. There is no pause after
the final invocation or a failure. The runner records the cooldown in
`campaign.json`. Use a fresh directory to change it.

## Reading the report

The serial controller uses `-p no:burst -n 0`, xdist uses `-p no:burst`, and
Burst runs via pytest with `-p no:xdist -p no:xdist.looponfail`. The runner
appends these flags to the manifest command. It sets
`PYTEST_XDIST_AUTO_NUM_WORKERS=2` for automatic counts and retains explicit
counts and scheduler choices. Without an explicit scheduler each engine
uses its own default. History is disabled. Python imports and OS caches
can still be warm.

An excluded serial collection and execution establish the reference. Each
of the three timed engines then runs once per round, rotating the starting
engine. The [real-suite checks](../real_suite/README.md) validate selected
node IDs, setup, calls, skips, xfails, XPASS, teardown, controller reports,
engine identity and worker counts. The adapter also compares non-engine
pytest entry points at session start in controllers and workers. It cannot
detect arbitrary late plugin registration. Full collection checks apply to
explicit placement and Burst's announced switch to loadfile.

The table shows matched node counts and median milliseconds from launch
to the earliest pytest call hook and to exit including output drain. The
number in parentheses counts workers making calls. A serial controller has
zero workers. Call hooks cannot establish CPU overlap. The
per-project JSON records the commands, plugin lists, installed versions,
machine, load, first setup, each executor's first call and call count, hashes,
fallback reasons, exit status and raw timings. On a nonzero pytest exit or
timeout, the adjacent log includes up to the last 8,000 bytes of captured
pytest output. Buffered output may be missing. The last visible test may
have finished before the timeout. Review the JSON and log before sharing.

**The denominator is always all 20 pins.** The 90% target requires 18 wins.

| Status | Rule |
| --- | --- |
| faster | At least three complete rounds, matching commands, plugins, selection and outcomes, every requested worker making calls on both engines, and strictly lower median Burst wall time than xdist |
| slower/tied | Same validation, with equal or higher median Burst wall time |
| fallback | A validated local Burst execution with a fallback diagnostic and zero workers in any round. Suppress Burst comparison timings |
| unsupported | Pytest usage error (exit 4) |
| incomplete | Other failures, timeouts, invalid or mismatched evidence, idle or skip-only workers, interrupted attempts or fewer than three parallel rounds |
| missing | No attempt recorded |

The score is descriptive. A small number of rounds, shared machine load or
a small median difference cannot establish a repeatable speedup. The smoke
command only checks the workflow. Keep the manifest, wheel, interpreter,
timeouts and round count fixed within a campaign.
