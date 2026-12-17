# File duration history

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

## Controls

- Set `PYTEST_BURST_HISTORY=0` to skip both reads and writes, for example
  when measuring cold runs. This leaves pytest's other caches enabled.
- `-p no:cacheprovider` disables history along with pytest's cache.
- `--cache-clear` clears pytest's cache before the run, including history.
  The run can then record fresh timings.

## Storage and limits

The default file is `.pytest_cache/d/pytest-burst/durations.json`. A custom
pytest `cache_dir` must be inside the project for history to work. Burst
needs no writable home directory. It keeps up to 4,096 timings (192 KiB
read limit), preferring the current run's first successful completions.

Keys hash the normalized path, file contents, full node selector, Python
major and minor version, pytest version, and selection settings including
`-k`, `-m` and `--deselect`. Burst stores no raw paths, arguments or node
IDs. A new build can invalidate hashes. Changes to dependencies or fixtures
can still make an estimate inaccurate.

The read overlaps discovery and worker launch. Burst allows up to 10 ms
more while Python initializes, then runs cold if the snapshot is unavailable.
Missing, corrupt or incompatible entries also run cold. Writers merge
under a nonblocking lock and replace the snapshot atomically. A busy lock
or unavailable cache can cost an update without affecting the test result.
