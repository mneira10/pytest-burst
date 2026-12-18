# Local pytest-xdist corpus at `f925c41`

**Burst beat xdist with matching results on 1 of 20 pins (5%).** The target
was 18 of 20. Click was the only validated parallel comparison. Its median
wall time was 24.6% lower with Burst. All 20 pins count, including projects
that could not establish a serial reference.

| Faster | Slower/tied | Fallback | Unsupported | Incomplete | Missing |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 0 | 3 | 0 | 16 | 0 |

All 16 incomplete attempts stopped before either parallel engine ran.
Two failed during build, one during collection and 13 during the serial
reference. Of those 13, nine hit the 120-second limit, three exited
nonzero and one failed trace validation. These attempts leave parallel
compatibility and performance unknown.

## Validated rounds

Times are **median first call / wall time in milliseconds** over three
rounds, both from process launch. Wall time includes output drain. A win
requires strictly lower median wall time than xdist. Counts are per
invocation. Workers are xdist / Burst workers making calls each round.
Serial calls ran on the controller.

| Pin | Result | Selected | Calls | Workers | Serial | xdist | Burst |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| [click](data/click.json) | faster | 2,707 | 2,683 | 2 / 2 | 2,379.0 / 6,288.2 | 2,934.1 / 6,264.2 | 2,900.8 / 4,725.2 |
| [attrs](data/attrs.json) | fallback | 1,432 | 1,422 | 2 / 0 | 1,574.3 / 9,213.0 | 2,538.9 / 7,745.6 | — |
| [sqlalchemy](data/sqlalchemy.json) | fallback | 1,211 | 1,203 | 4 / 0 | 1,626.2 / 6,424.7 | 4,591.7 / 8,061.1 | — |
| [networkx](data/networkx.json) | fallback | 9,883 | 9,650 | 2 / 0 | 10,209.6 / 104,943.4 | 10,354.2 / 68,716.5 | — |

* Click loaded pytest-randomly. Burst switched to full collection with
  `loadfile` each time, with 1,400 and 1,283 calls on its two workers.
* For attrs, Burst reported an unknown `hypothesispytest` plugin
  (`_hypothesis_pytestplugin`, Hypothesis 6.177.0). SQLAlchemy triggered
  the `--maxfail` restriction and NetworkX triggered `--pyargs`. All three
  used the controller in every round. The table omits Burst timings for
  these serial fallbacks.

## Incomplete attempts

The harness stopped each pin at the first failed stage. Counts here are
serial selections only. A dash means no validated selection. The failure
notes summarize local logs and status records. Timeout records do not
identify the slow test or its cause.

| Pin | Selected | Last stage and evidence |
| --- | ---: | --- |
| [dateutil](data/dateutil.json) | — | Offline dependency check failed. The shallow build reported `0.1.dev1+g261e29139`, below freezegun’s `>=2.7` requirement. |
| [pipx](data/pipx.json) | — | Offline build failed. python-sbom-backend 0.1.1 could not import `python_sbom`. |
| [sanic](data/sanic.json) | — | Collection exited 2. The tests imported `OP_TEXT` from `websockets.frames`, unavailable with websockets 17.4. |
| [black](data/black.json) | 758 | Reference exited 0. The validator rejected the call sequence. |
| [pip](data/pip.json) | 2,229 | Reference exited 1. Network requests failed, sockets were blocked and wheel tests rejected file mode `0600`. |
| [pillow](data/pillow.json) | 6,467 | Reference exited 1. Five Wayland clipboard tests failed in ImageGrab. |
| [geopandas](data/geopandas.json) | 2,586 | Reference exited 1. Three URL requests failed at name resolution in the offline sandbox. |
| [build](data/build.json) | 431 | Reference timed out. |
| [dask](data/dask.json) | 1,309 | Reference timed out. |
| [datasette](data/datasette.json) | 5,529 | Reference timed out. |
| [fpdf2](data/fpdf2.json) | 3,296 | Reference timed out. |
| [mypy](data/mypy.json) | 15,248 | Reference timed out. |
| [pip-tools](data/pip-tools.json) | 1,079 | Reference timed out. |
| [pypdf](data/pypdf.json) | 3,151 | Reference timed out. |
| [urllib3](data/urllib3.json) | 3,050 | Reference timed out. |
| [xarray](data/xarray.json) | 18,881 | Reference timed out. |

Separate [recipe checks](https://github.com/mneira10/pytest-burst/pull/27)
reached serial collection for dateutil, pipx and Sanic with changed inputs.
[A targeted Black test](https://github.com/mneira10/pytest-burst/pull/29)
produced four unittest subtest reports and a parent report for one call,
which the original validator rejected. These diagnostics are outside the score.

## Unscored attrs diagnostics

Two separate one-round checks kept the original command and sandbox.
An initial Hypothesis candidate fell back on the project's `collect_ignore`.
A local wheel then combined PRs #26–31, including
[Hypothesis support #30](https://github.com/mneira10/pytest-burst/pull/30),
with [scoped `collect_ignore` #32](https://github.com/mneira10/pytest-burst/pull/32)
and [Hypothesis profiles #33](https://github.com/mneira10/pytest-burst/pull/33).
A startup conflict was resolved manually to retain both checks.
With that wheel Burst switched to `loadfile` and its workers made 1,043
and 379 calls, against 695 and 727 for xdist. Both diagnostics matched
the baseline selection and outcome hashes. Neither replaces the fallback
or establishes a speedup.

## Method and limits

The [wheel source](https://github.com/mneira10/pytest-burst/tree/f925c4167b15ee78634e15e0270d5b8ac0c3b98c)
and [manifest](https://github.com/mneira10/pytest-burst/blob/f925c4167b15ee78634e15e0270d5b8ac0c3b98c/benchmarks/corpus/projects.toml)
are pinned to `f925c41`. The campaign ran on 17 December 2026. Click ran
earlier on the same laptop. Its copied record passed the same checks.
The remaining 19 ran at `8f8c7bd`, which changed only the root README.
All shared the [campaign settings and SHA-256 hashes](data/campaign.json).
Each pin had one baseline attempt.

* Shared Linux x86-64 laptop, Core i9-9880H, 16 logical CPUs, affinity 2–5.
  Host one-minute load at launch ranged from 0.49 to 5.14. Three rounds with
  changing load and potentially warm caches cannot establish a repeatable
  speedup. The 20 pinned jobs form a convenience sample.
* uv 0.12.10, CPython 3.12.14, Bubblewrap 0.12.0. Only fetch had network
  access. Builds and pytest ran offline. The 19 new runs inherited
  `umask 077` to protect local output. This can affect permission tests
  such as pip's. Click's mask was unrecorded.
* Each engine kept the pinned invocation, addopts and plugin discovery,
  plus the harness engine flags. Automatic counts used two workers.
  Default schedulers can differ. Measured environments used pytest 9.2.0
  and xdist 3.9.0 except mypy (9.1.1 and 3.8.0).
* Serial collection and a serial execution established the reference
  outside the samples. Each round rotated the starting engine. The probe
  checked selected IDs, setup, calls, skips, xfail/XPASS, teardown,
  forwarded reports, engine identity and workers. All requested workers
  had to make calls for a parallel comparison.
* Session-start checks compare non-engine pytest entry points. They cannot
  establish identical late plugin registration, fixture lifetimes, side
  effects or coverage artifacts. Call hooks cannot prove CPU overlap.
  The reviewed JSON retains commands, plugins, versions, hashes, timings
  and per-executor calls where available. It excludes logs and per-test traces.

## Verify or repeat

From the repository root with CPython 3.12.14 and the baseline commit
available locally, score the [saved JSON](data/) offline in Bash. Use the
original harness even if the current manifest has changed.

```bash
base=f925c4167b15ee78634e15e0270d5b8ac0c3b98c
study=$PWD/benchmarks/studies/corpus_f925c41
src=$(mktemp -d)
git archive "$base" benchmarks | tar -x -C "$src"
runner="$src/benchmarks/corpus/local.py"
uv run --offline --no-project --python 3.12.14 python "$runner" report "$study/data"
```

To repeat the campaign, review the [pinned recipes and isolation requirements](https://github.com/mneira10/pytest-burst/blob/f925c4167b15ee78634e15e0270d5b8ac0c3b98c/benchmarks/corpus/README.md).
Follow the setup instructions in a clean checkout of `$base` and activate
the environment. Compare the wheel hash to [campaign.json](data/campaign.json).
A rebuild can produce different bytes. Dependency resolution uses a
2026-12-17 00:00 UTC cutoff, without transitive hash locks.

Run one batch at a time. A nonzero batch status can indicate a recorded
failure. Review it and continue with the next distinct pins. Keep each
new campaign in its own directory.

```bash
out=$(mktemp -d)
wheel=target/corpus-wheel/pytest_burst-0.1.0-py3-none-linux_x86_64.whl
sha256sum "$wheel" benchmarks/corpus/projects.toml
runner=benchmarks/corpus/local.py
run_batch() {
    flock /tmp/pytest-burst-corpus.lock taskset -c 2-5 python "$runner" \
        run "$out" "$@" --fetch --wheel "$wheel" --repeats 3 --timeout 120
}
run_batch click
(
    umask 077
    run_batch attrs dateutil black build
    run_batch sqlalchemy datasette urllib3 pip-tools sanic
    run_batch pip pipx mypy networkx
    run_batch pypdf fpdf2 pillow
    run_batch geopandas dask xarray
)
python "$runner" report "$out"
```
