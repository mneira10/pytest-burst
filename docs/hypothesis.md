# Running Hypothesis properties with Burst

Install Hypothesis 6.177.0 alongside Burst on Python 3.11 or newer. Both
launchers use the installed `hypothesispytest` entry point. If xdist is
installed too, select Burst with `-p no:xdist` on the pytest command line.

```sh
burst -n 2
pytest -p no:xdist -n auto -m hypothesis --hypothesis-seed=0
burst -n 2 --hypothesis-profile=ci --hypothesis-show-statistics
pytest --disable-plugin-autoload -p burst -p hypothesispytest -n 2
```

Hypothesis marks properties during collection and uses constants from
imported modules when generating examples. With the plugin enabled, Burst
announces a switch from worksteal to [loadfile](placement.md). Each worker
collects the whole selection before any tests run. A property and all its
examples run on one worker. Explicit placement modes keep their normal
grouping rules.

Workers receive the effective profile, verbosity, seed, statistics and
explain options, including values from pytest `addopts`. Register profiles
in a conftest loaded at startup. The installed plugin runs health checks
and reports failing inputs. The controller prints statistics once when
requested and includes per-property statistics in JUnit XML. With the
optional Hypothesis codemods dependency, it can also suggest a patch with
failing examples.

## Profiles in `pytest_configure`

Burst recognizes a single, undecorated project hook that registers and
loads one named profile in a startup `conftest.py`. Import the names
directly, as in this example.

```python
from datetime import timedelta
from hypothesis import HealthCheck, settings


def pytest_configure(config):
    settings.register_profile(
        "local",
        settings(
            deadline=timedelta(milliseconds=500),
            suppress_health_check=[HealthCheck.too_slow],
        ),
    )
    settings.load_profile("local")
```

Use the same literal name in both calls. Options can go directly on
`register_profile` or inside `settings(...)`. Burst recognizes literal
`max_examples`, `derandomize`, `database=None`, numeric or disabled deadlines,
`timedelta` with numeric keyword arguments, and lists or tuples of
`HealthCheck` members. Ordinary fixtures with literal parameters can share
the conftest.

Burst inspects the loaded hook and its source without calling it again.
Pytest runs it once per process before the installed plugin applies CLI
overrides. Conditional hooks, helper calls, reads of worker state, other
settings and extra statements in the hook keep the run on regular pytest.

## When Burst uses regular pytest

Burst checks the installed distribution, version, plugin hooks and options.
It falls back before dispatch for unreviewed versions, shadowed modules
or entry points, custom Hypothesis entry points, or a conftest that workers
could miss at startup. Keep `.*` or `.hypothesis` in `norecursedirs` so
the plugin does not need to warn about collecting its own storage directory.

Observability enabled at startup through settings, callbacks or experimental
environment variables also uses regular pytest. Individual tests can enable
observability later. Hypothesis writes those files on the worker and the
controller reports their locations. Use serial pytest for callbacks or
other test code that requires shared process state.
