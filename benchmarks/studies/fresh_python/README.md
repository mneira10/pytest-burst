# Which Burst imports does a worker need?

In eight fresh two-worker launches, the two Burst imports at worker startup
took a median of **2.47 ms of process CPU per worker on main and 1.27 ms
after the split**. The median for importing pytest itself was 81.54 ms
across all 16 workers. This is a small reduction in one part of startup. The study
doesn't measure a change in end-to-end speed.

## Attribution

On `b36416d`, each worker imported all of `preflight` for the trusted module
names and link check. That loaded the plugin registry and its adapters.
The pytest entry point then imported the controller bridge. In a separate
[cProfile run](../startup_costs/sample.py) on the tiny suite, each worker
made 314 calls to importlib's `_find_and_load`. The four calls to
`importlib.metadata.distributions` through the native launcher and three
through pytest came from pytest's rewrite discovery and pluggy's entry
point loader, including discovery of the benchmark probe. The native
launcher explicitly requests `-p burst`. Removing that lookup could change
plugin order.

The worker now imports [two shared checks](../../../python/pytest_burst/_collection_checks.py)
and the normal pytest plugin. In these runs, `preflight`, `_controller`,
`_plugins`, `_accept`, `_async` and `_hypothesis` stayed unloaded through
exit. The controller still imports the bridge before initial conftests,
and pays for one extra small module at preflight. Workers retain early
stdlib imports so a conftest directory can't supply `hashlib` or `base64`.
Workers requiring plugin validation still load the registry. Active
coverage also imports the bridge. The measured saving doesn't apply
unchanged to those configurations.

## Measurements

[Raw launches in order](imports.jsonl) give CPU nanoseconds, Burst modules
present at exit and passing calls per worker. Each cell below sums the
inclusive import of `pytest_burst.plugin` and either `pytest_burst.preflight`
or `pytest_burst._collection_checks`, in ms for gw0 / gw1. The overall
medians use the eight individual worker sums per build.

| Launcher | Fixture | First build | Main | Candidate |
| --- | --- | --- | ---: | ---: |
| burst | tiny | main | 2.48 / 2.50 | 1.64 / 1.30 |
| pytest | mixed | candidate | 2.46 / 2.68 | 1.17 / 1.27 |
| pytest | tiny | main | 2.26 / 2.57 | 1.27 / 1.18 |
| burst | mixed | candidate | 2.34 / 2.47 | 1.27 / 1.18 |

The [driver](measure.py) uses the [startup fixtures](../startup_costs/),
installed entry points, pytest11 autoload and the usual xdist exclusions
to avoid conflicting options. Tiny streams six files. Mixed selects eight
items with aliases, selectors, recursion and a project hook requiring
automatic loadfile. Each launch uses a fresh project, home, cache and
processes. The [validator](../../validation.py) checks the expected IDs,
body entries, ordered passing phases, replayed controller reports, both
workers' participation and exit status. Fallback or a wrong distribution
switch fails the run.

The private [sitecustomize observer](observe.py) wraps CPython's import
loader and times uncached imports of `pytest` and `pytest_burst.*` using
`process_time_ns`. Nested imports count only inside their parent. The
observer records later imports such as `_batch` separately. Times include
instrumentation. The worker module executed by `-m` and the interpreter's
startup and shutdown are outside these sums. Each pair is one observation
on a shared machine with a single logical CPU and 20% quota.

## Replay

Use two separate environments with CPython 3.12.14 and the
[pinned requirements](../../requirements.txt), including pytest 9.2.0.
Install a Burst wheel from each revision. Here both used the same Linux
x86-64 development wheel from `b36416d049be2c4878916a5b5c82891de764d1e0`
(SHA-256 `b5204e822f6354ea0a59e472a62a67a8f121b2c0d5a5adda0b2a7aa366cca9b1`).
The candidate replaced its entire Python package with the checkout.
Package sources and native binaries were compared byte for byte. The final
import lint comments leave the compiled code identical. This procedure
doesn't exercise wheel building.

Run from the repository root with BASE and CAND pointing to the respective
Python executables. Precompile installed bytecode and warm the tiny case
once per environment. Pytest's rewrite cache can persist in the install.
Use the same driver for both builds and run one command at a time.

```sh
run=benchmarks/studies/fresh_python/measure.py
"$BASE" -I "$run" base burst tiny
"$CAND" -I "$run" candidate burst tiny
"$CAND" -I "$run" candidate burst-pytest mixed
"$BASE" -I "$run" base burst-pytest mixed
"$BASE" -I "$run" base burst-pytest tiny
"$CAND" -I "$run" candidate burst-pytest tiny
"$CAND" -I "$run" candidate burst mixed
"$BASE" -I "$run" base burst mixed
```
