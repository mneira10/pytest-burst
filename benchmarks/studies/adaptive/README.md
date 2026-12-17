# Adaptive work stealing on a local Linux host

The [driver](compare.py) compared release wheels from `61cec2d` and the
adaptive change with CPython 3.14.7 and pytest 9.2.0 on Linux x86-64.
Each sample used a fresh temporary project, `burst -n 2 -q`, default
worksteal, tracing on, history off and no split override. The driver
alternated launch order for five rounds. Times include launch through
shutdown. OS caches could be warm.

| Workload | Before median | Adaptive median | Workers importing the main file before → after |
| --- | ---: | ---: | ---: |
| 96 × 12 ms | 1.850 s | 1.254 s | 1 → 2 |
| Same plus a one-test file | 1.814 s | 1.225 s | 1 → 2 |
| 350 ms import, 96 cheap tests plus a one-test file | 0.914 s | 0.897 s | 1 → 1 |
| 96 cheap tests | 0.521 s | 0.532 s | 1 → 1 |

Each main-file test recorded its index in a per-worker log. The driver
checked the pass count, every index exactly once, the number of importing
workers and the transfer trace. All five runs per case had the same worker
counts. The slow cases used sleeps and saved about 32% in wall time.
The cheap-only median rose by 11 ms. The small differences for the cheap
cases are within run-to-run variation. These samples cannot predict gains
for CPU-bound workloads or suites with uneven item durations.

## Reproduce

Build each revision with `uv build --wheel` and install the wheels into
separate virtual environments with the same Python and pytest versions.
Pass both native launcher paths in order.

```sh
python benchmarks/studies/adaptive/compare.py /path/to/before/bin/burst /path/to/after/bin/burst
```

Raw wall times in seconds, in round order

| Workload | Before | Adaptive |
| --- | --- | --- |
| Slow | 2.1635, 1.8237, 1.8573, 1.8375, 1.8499 | 1.2424, 1.2537, 1.2819, 1.2206, 1.2681 |
| Slow + tiny | 1.8137, 1.7910, 1.8677, 1.7180, 1.8315 | 1.2562, 1.2246, 1.3269, 1.2170, 1.1198 |
| Slow import + tiny | 0.9270, 0.9318, 0.8857, 0.8960, 0.9138 | 0.8971, 0.9335, 0.8886, 0.9001, 0.8823 |
| Cheap | 0.5142, 0.5212, 0.4966, 0.5386, 0.5618 | 0.5319, 0.5408, 0.4955, 0.5136, 0.5505 |
