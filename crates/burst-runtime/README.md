# burst-runtime

Local pytest worker processes and the JSON-lines boundary for Burst. The
coordinator owns discovery, file freshness, scheduling, signals, fallback and
the aggregate exit status. This crate never schedules or retries work.

## Coordinator API

All types are exported from `burst_runtime`.

1. Decode one `ControllerRequest` with serde. Its required fields are
   `type: "run"` (Rust field `kind: RequestType::Run`), `python`, `workers`,
   `dist`, `testrun_uid`, `paths` and `args`. Optional fields are `maxfail`
   (defaults to zero), `python_files`, `norecursedirs`, `ignore` and
   `ignore_glob` (each an optional list of strings). With an explicit
   `--basetemp`, the optional `basetemp` string is the absolute directory
   initialized by pytest on the controller. The pool appends
   `--basetemp=<base>/popen-gwN` to each worker's own `init` arguments.
2. `WorkerPool::spawn(&request)` starts the requested positive number of
   workers in the current directory. It queues initialization and returns
   without a readiness barrier.
3. Poll `pool.recv_timeout(duration)?`. `Some((index, event))` identifies the
   next worker with an event. `None` means the poll interval elapsed. Even
   when idle, keep polling to notice process failures and worker deadlines.
4. On `WorkerEvent::Ready` or a validated `WorkerEvent::Done`, the worker is
   idle. Use `pool.dispatch(index, task_id, path)?` to assign one file or node
   ID. The pool reserves each `u64` ID once across all workers, including after
   completion. Dispatch queues the write. Only `Collected` acknowledges the
   selection, and only `Done` completes the assignment.
5. Serialize `ControllerResponse::Worker { worker_id: worker_id(index), event }`
   to forward the event with a flat `worker_id` field (`gw0`, `gw1`, …).
   After clean shutdown, serialize `ControllerResponse::Finished { exitstatus }`
   with the coordinator's aggregate result. Fail the run on runtime errors.

The default startup deadline is 60 seconds per worker. Tasks have no default
deadline because long-running tests are valid. Use
`WorkerPool::spawn_with_timeouts(&request, startup, Some(task_limit))` to set
both. The limits run until Ready and Done respectively and are checked while
polling, including when another worker is active. `spawn_in` adds an explicit
working directory before the two timeout arguments.

## Explicit temporary directories

Give each run its own disposable `--basetemp` outside the project, working
directory and collection paths. **Pytest removes existing contents.** The
controller asks pytest's temporary path factory to prepare the base once,
before worker collection, even if no test ultimately requests `tmp_path`.
Each worker's pytest manages its own child directory, including for `-n1`.

Overlapping or ambiguous paths and a disabled `tmpdir` plugin trigger serial
fallback before Burst initializes the base. Serial pytest retains its usual
cleanup behavior when a fixture requests a temporary directory. Without
`--basetemp`, workers keep pytest's default temporary directory handling.

## Failure and shutdown

- A transport, protocol or deadline failure returns `RuntimeError` with worker
  and task IDs when known. Further dispatch and receive calls return that
  failure. A rejected local dispatch (busy worker, reused ID, invalid index or
  empty path) sends nothing.
- Once all assignments have completed, call `pool.shutdown(timeout)`. It also
  handles workers still starting. Shutdown checks pending events, late teardown
  errors, clean EOF and process exit status. Calling it with outstanding tasks
  fails the run.
- On interruption or failure, `pool.cancel(grace)` queues shutdown behind any
  accepted commands, drains and discards remaining events, and preserves the
  first error. If reports still matter, stop assigning, poll until Done and use
  normal shutdown. Cancellation allows current work to finish during the grace
  period. It cannot guarantee fixture teardown after forced termination.
- Both calls consume the pool and use one deadline across all workers. On
  timeout the result is an error. Dropping the pool kills and waits for any
  unreaped workers, including after partial startup. On Unix, forced cleanup
  targets worker process groups. On Windows only direct workers are killed.
  Detached descendants are outside the pool's control.

## Worker protocol

The process is `<python> -m pytest_burst.worker`. Rust sets
`PYTEST_BURST_WORKER=1`, `PYTEST_XDIST_WORKER=gwN`,
`PYTEST_XDIST_WORKER_COUNT`, `PYTEST_XDIST_TESTRUNUID` and UTF-8 standard I/O.
Stdin and stdout carry one UTF-8 JSON object per newline. Each worker event
has a 64 MiB limit including the newline. Workers must isolate test output from
stdout. Stray bytes, truncated lines and malformed frames fail the run. Stderr
is inherited for diagnostics.

| Command | Expected events |
| --- | --- |
| `{"type":"init","args":[]}` | One `ready` |
| `{"type":"run","task_id":7,"path":"test_cart.py"}` | One `collected`, any `collect_report` events, item `report` events, then one `done`. Each carries the assigned `task_id`. |
| `{"type":"run_adaptive","task_id":7,"path":"test_cart.py"}` | As for `run`, with optional `checkpoint` events between items. Each requires a reply. See [batch ownership and grants](batches.md). |
| `{"type":"shutdown"}` | Clean EOF and process status zero after session teardown |

`{"type":"error","message":"…"}` is fatal at any point, including shutdown.
It becomes a runtime error. A failed test is an ordinary report.

`collected.nodeids` is the ordered list of selected occurrences. `report.data`
and `collect_report.data` retain the serialized pytest dictionaries. The
worker adds a top-level, zero-based `item_index` to each test report. This
extension disambiguates repeated node IDs. An omitted index is accepted only
for a unique node ID. The runtime requires setup, call and teardown in order,
with call omitted for skipped or failed setup. A skip or xfail during call
still needs teardown. Replayed phases, stale task IDs, incomplete sequences
and inconsistent task results are fatal.

Pytest 9 can emit zero or more built-in subtest reports between a passing
setup and the parent call report. Each carries `_report_type: "SubTestReport"`,
`_subtest.context` and the enclosing item's node ID and index. They have
`when: "call"` and contribute failures to the task result even if the parent
passes. Only the parent call advances the phase, and only teardown completes
an item. The worker may include `_burst_subtest_order` for parameter order and
`_burst_subtest_repr` for values formatted on a pytest 9.0 worker.

`done.exitstatus` is local to the assignment. Codes are 0 for success, 1 for
test failures or continued collection errors, 2 for interrupted collection,
4 for a usage error and 5 for no selected items. A collection error that
prevents execution must acknowledge an empty selection. The coordinator must
route modes that omit selected tests or phases (such as collect-only and
early stopping) through a compatible fallback before dispatch.

## Tests

`cargo test -p burst-runtime` uses a temporary Python module and the standard
library. Set `BURST_TEST_PYTHON` to choose the interpreter. With pytest
installed in that interpreter, run
`cargo test -p burst-runtime -- --include-ignored` to exercise actual serialized
pytest reports as well. Neither suite needs the production worker.
