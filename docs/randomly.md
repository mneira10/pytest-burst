# Using pytest-randomly with Burst

Install pytest-randomly in the same environment as Burst. The installed
`randomly` pytest11 entry point works with either launcher. If xdist is also
installed, select Burst with `-p no:xdist` on the pytest command line.

```sh
burst -n 2
pytest -p no:xdist -n 2 --randomly-seed=123
burst -n 2 --randomly-seed=last
burst -n 2 --randomly-dont-reorganize
pytest --disable-plugin-autoload -p burst -p randomly -n 2 --randomly-seed=0
```

## Replaying a run

Pytest-randomly resolves the seed in the controller. The usual pytest header
shows the seed unless output options suppress it. The plugin handles the
default, an explicit integer and `last` with pytest's cache. Burst passes the
resolved integer to every worker, including when options come from `addopts`.
The installed plugin runs its own setup, call and teardown hooks. Use the
same plugin version, node IDs and seed to reproduce per-test random values.

By default, pytest-randomly shuffles across modules. Burst announces a switch
from `worksteal` to [full collection with `loadfile`](placement.md). Every
worker collects and shuffles the whole selection before the first test runs.
Burst checks that workers agree on ordered node IDs and placement keys.
With one worker, execution follows that order, even for files of different
sizes. With multiple workers, Burst keeps the order within each placement
unit. Scheduling, cross-file execution order and completion order can vary.
A single file forms one unit under `loadfile`. Explicit `loadscope`,
`loadgroup` and `loadfile` retain their usual grouping rules.

`--randomly-dont-reorganize` keeps per-test reseeding and permits normal
streaming worksteal when the rest of the selection allows it. Workers can
then import and collect different files. Keep collection deterministic and
avoid relying on random values consumed by imports or on shared process
state across tests.

## When Burst uses regular pytest

Burst checks the distribution, module, registered hooks and options for
pytest-randomly 3.16.0, 4.0.0, 4.0.1, 4.1.0, 5.0.0 and 5.1.0. Other
versions, unrecognized plugins, a local module or entry point shadowing the
worker plugin, custom `pytest_randomly.random_seeder` entry points and
`--randomly-dont-reset-seed` use serial pytest with a diagnostic before
dispatch. Third-party seeders can change the state after each reset and
can resolve differently on workers. Without per-test resets, random draws
can depend on all preceding tests in a process. With plugin autoload disabled,
load the entry point explicitly with `-p randomly`. To disable the plugin
for a run, use pytest's `-p no:randomly`.
