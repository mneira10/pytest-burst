# Worker starts for one explicit loadfile target

On the same synthetic eight-item file, both installed commands avoided
one idle worker with [`--burst-auto-files`](../../../docs/placement.md#automatic-workers-for-explicit-files).
The default and opt-in runs used `-n auto --dist=loadfile test_one.py`
with no worker override or numeric ceiling.

| Command | Option | Worker sessions | Test body calls by worker | Passed | Exit |
| --- | --- | ---: | --- | ---: | ---: |
| `burst` | default | 2 | gw0 8, gw1 0 | 8 | 0 |
| `burst` | `--burst-auto-files` | 1 | gw0 8 | 8 | 0 |
| `pytest` | default | 2 | gw0 8, gw1 0 | 8 | 0 |
| `pytest` | `--burst-auto-files` | 1 | gw0 8 | 8 | 0 |

Each run used a fresh project and the existing benchmark probe and validator.
The probe records a session per process, including idle workers. The validator
checks worker identities and counts, the eight expected IDs, test bodies,
setup, call and teardown reports in workers and the controller, and exit
status. The driver also checks order and rejects fallback. These are process
counts from one pair per command. They do not establish a timing improvement
or parallel throughput.

The run used Linux x86-64, Python 3.12.14, pytest 9.2.0 and the pinned
[benchmark dependencies](../../requirements.txt). The development wheel
from `b36416d` had SHA-256
`b5204e822f6354ea0a59e472a62a67a8f121b2c0d5a5adda0b2a7aa366cca9b1`.
Only the installed `plugin.py` was replaced. Installed Python sources and
the unchanged native binary were byte-checked. Two CPUs were visible to
affinity detection with a shared 20% CPU quota.

## Replay

Install a wheel containing this change and the pinned benchmark dependencies
in a fresh environment. Run from the repository root with two CPUs visible
to the process. On Linux, use `taskset -c` with two allowed CPU numbers if
necessary. The driver checks this condition before launching.

```sh
python -I benchmarks/studies/focused-loadfile/sample.py burst
python -I benchmarks/studies/focused-loadfile/sample.py burst-pytest
```

For deterministic controls on any CI host, [the acceptance tests](../../../tests/acceptance/test_auto_files.py)
simulate three visible CPUs in the controller and inspect real worker starts
and test calls. The replay above uses the operating system's CPU detection.
