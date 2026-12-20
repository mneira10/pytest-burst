# File duration history

## Streaming worksteal

Both `pytest -n auto --dist=worksteal` and `burst` learn from successful file
assignments. The estimate is the last elapsed time from dispatch through
collection, execution and reporting. Failed and fully deselected files do
not update it. A file split across two workers also leaves its whole-file
estimate unchanged. Burst publishes updates after workers shut down cleanly.
The [adaptive split decision](../crates/burst-runtime/batches.md) uses live
phase timings even with history disabled. A long file duration alone cannot
distinguish a slow import from expensive tests. Splitting one file leaves
updates for other successful files intact.

The scheduler assigns known files to the least loaded eligible worker and
runs longer files first within each queue. Unknown files keep round-robin
placement. Only files discovered so far can compete for a slot. Every run
still discovers, validates and collects its own files.

## Loadfile

For a small repeated selection, `--dist=loadfile` can use the previous
run to break a tie in selected item counts. For example, run this command twice.

```sh
burst -n 2 --dist=loadfile test_a.py test_b.py test_c.py test_d.py
```

If each file selects two tests, the first run pairs A with C and B with
D. If A and C dominate execution time, Burst can put them on different
workers next time. The [synthetic example](../benchmarks/studies/loadfile_history/README.md)
includes a case where changing costs make yesterday's assignment worse.

The rule applies to two or more workers, with more files than workers
and at most two files per worker. All files must select the same number
of items, from one to seven. In this case every reservation is immediate.
If some workers will run only one file, Burst gives them the most
expensive files. It then pairs the costliest remaining files with the
cheapest.
It changes the count-based order only if the highest estimated worker
total drops by at least 50 ms and 10%. These margins limit changes due
to noise. A single worker still follows the complete collection order.
Larger units keep their [deferred reservations](placement.md#execution-and-limits).

Burst times dispatch through validated completion **after collection**.
The measurement includes reporting and waiting for CPU. Streaming
measurements include collection and stay separate. Only a complete,
successful loadfile run with clean worker shutdown can replace the
previous selection's timings. A crash, interruption or failed test leaves
the snapshot alone. Every worker still collects and agrees on the entire
manifest before any assignment.

## Controls

- Set `PYTEST_BURST_HISTORY=0` to skip both reads and writes, for example
  when measuring cold runs. This leaves pytest's other caches enabled.
- `-p no:cacheprovider` disables history along with pytest's cache.
- `--cache-clear` clears pytest's cache before the run, including history.
  The run can then record fresh timings.

## Storage and limits

The default directory is `.pytest_cache/d/pytest-burst/`. A custom
pytest `cache_dir` must be inside the project for history to work. Burst
needs no writable home directory. Streaming uses `durations.json` with
up to 4,096 timings (192 KiB read limit), preferring the current run's
first successful completions.

Keys hash the normalized path, file contents, full node selector, Python
major and minor version, pytest version, and selection settings including
`-k`, `-m` and `--deselect`. Burst stores no raw paths, arguments or node
IDs. A new build can invalidate hashes. Changes to dependencies or fixtures
can still make an estimate inaccurate.

Loadfile stores one selection in `loadfile.json` (4 KiB read limit).
The key also covers the worker count and full ordered manifest, including
every occurrence of repeated IDs. The controller fingerprints only explicit
Python files or selectors under the working directory, up to 128 files
and 896 targets. Source contents, arguments and manifest strings each
have a separate 1 MiB budget. Directory targets, links, missing files
and mismatched file keys keep the original schedule. A changed file,
changed selection, missing duration or duration outside the range
of 1 ns to 24 hours invalidates the whole estimate.

Reads overlap worker launch. Streaming allows up to 10 ms more while
Python initializes. Loadfile takes the result only if ready when collection
finishes. Missing, corrupt or incompatible entries run cold. Writers use
a nonblocking lock and replace snapshots atomically. Streaming merges
updates. Loadfile waits up to 25 ms for publication after shutdown.
A busy lock or unavailable cache can cost an update without affecting
the test result.
