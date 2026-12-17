# pytest-burst

**Start running tests before collection finishes.**

Burst is a planned local alternative to pytest-xdist. We want pytest to spend
nearly all its time running tests and fixtures. That means cutting the cost of
worker startup, collection and coordination.

**Burst is in the design stage.** There is no runner to install yet. Both
commands below are proposed interfaces. Performance targets are unverified.

## Keep your pytest command

Our first milestone is to replace xdist in CI without changing this command.

```sh
pytest -n auto --dist=worksteal
```

The native Rust command would use the same scheduler, with adaptive work
stealing by default. It would also accept a single pytest node ID.

```sh
burst tests/test_cart.py::test_checkout
```

## How a run would work

[Each xdist worker collects the whole suite][xdist] before the controller
distributes tests. Burst would schedule a file as soon as it finds it.
While one worker imports a slow module, another could already be running tests.

1. **Discover files in Rust.** Walk the requested paths, queue candidate files
   immediately and update an incremental index. Treat the index as a hint.
   Check for new, changed and deleted files on every run.
2. **Collect on demand in Python.** A thin plugin asks pytest to collect each
   assigned file and run the selected items. Pytest resolves dynamic tests,
   parametrization, fixtures, selectors and [collection hooks][hooks].
3. **Balance work in Rust.** Give each worker a double-ended queue. Start the
   most expensive known tasks first, using past durations. Without history,
   spread files round-robin. Idle workers steal unstarted work from queues
   with the most time remaining, keeping tests that share fixtures together
   where possible.

Some plugins need the whole suite to decide what runs. If a hook requires
that view or its behavior is unknown, fall back to full pytest collection
**before any test starts** and explain why. If collection fails after tests
have started, report the error and fail the run without replaying tests.

## Contributor roadmap

### 1. Prove the cold CI path

- [ ] Connect the Rust scheduler to two local pytest workers through a Python
  plugin. Run the CI command above on two cores with no daemon or cached
  index. Check the exit code against pytest for a passing and a failing run.
- [ ] Prove early execution with two files. Block collection of one until
  a test in the other signals that it started. Fail on timeout and verify
  that every selected test ran exactly once.
- [ ] Force one worker to fall behind. Trace a successful file steal and
  check that no running test changes owners.
- [ ] Reconcile selected items with worker reports. Drop a result, deliver
  one twice and change a queued file in separate tests. Detect missing or
  duplicate results and reject stale work before execution.

### 2. Match pytest and xdist behavior

- [ ] Wire the native `burst` command to the same scheduler. Test `-n auto`,
  `-n N`, serial `-n 0` and `--maxprocesses` through both entry points.
- [ ] With both plugins installed, let only one register the shared flags.
  Test explicit selection of either plugin and give a clear error if the
  choice is ambiguous.
- [ ] Match [xdist worker identities][workers]. Verify distinct `worker_id`
  values and a shared `testrun_uid` per run. Check `PYTEST_XDIST_WORKER`,
  `PYTEST_XDIST_WORKER_COUNT` and `PYTEST_XDIST_TESTRUNUID` in each worker.
- [ ] Match pytest selection for paths, node IDs, `-k`, `-m`, `--collect-only`,
  config files, nested `conftest.py` files and generated parameters. Verify
  the fallback with a plugin that deselects items based on another file.
- [ ] Compare fixture setup and teardown, captured output, tracebacks, JUnit XML
  and exit codes for passes, failures, skips, expected failures, collection
  errors and empty selections.
- [ ] Exercise `-x`, Ctrl-C and worker crashes. Stop dispatch, run fixture
  teardown on surviving workers and report interrupted work.
- [ ] Enforce [distribution modes][modes] as placement constraints. Verify
  that steals keep each file (`loadfile`), class or module (`loadscope`),
  and `xdist_group` set (`loadgroup`) on one worker.

### 3. Handle a single large file

- [ ] Split collected items into batches only when the estimated time saved
  outweighs collection and fixture setup on another worker. Respect placement
  constraints and compare fixture counts and wall time with an unsplit run.
- [ ] Have the donor remove an unstarted batch and acknowledge its release
  before the recipient can run it. Verify the recipient collects matching
  node IDs. Delay or duplicate acknowledgements and crash a worker during
  transfer. Assert one execution per item or fail if ownership is uncertain.

### 4. Ship a local v1

- [ ] Run Rust scheduler tests and end-to-end pytest comparisons in CI across
  supported Python and pytest versions on Linux, macOS and Windows.
- [ ] Build wheels with the native command and plugin. Test both entry points
  in fresh environments, document installation, migration and known limits,
  then publish a tagged release with benchmark data.

Remote execution and custom xdist schedulers are outside v1.

### 5. Optimize local runs after v1

- [ ] Try an optional persistent local process. Isolate imports, fixtures and
  plugin state per run. Change source, `conftest.py`, configuration, environment
  variables and plugins between runs. Invalidate affected state and compare
  each result with a fresh process.
- [ ] Fall back to fresh workers when forking is unsafe or unavailable. Test
  recovery after a warm process crashes and cancellation during teardown.
- [ ] Add resource limits, exclusive tests and explicit groups. Verify that
  concurrent tests respect each constraint. Explore watch mode and profiling.

## How to measure progress

**Correctness comes first.** Check node IDs, execution counts, outcomes,
reports and exit codes against pytest before accepting any timing.

1. Publish a seeded suite generator, benchmark harness and raw results. Pin
   Python, pytest and plugin versions. Record hardware, OS and worker counts.
2. Run serial pytest, xdist with `--dist=worksteal` and both Burst entry points
   on the same machine. Fix the parallel worker count. Repeat each case
   30 times. Clear Burst state before each cold run and prime it once
   before the warm series.
3. Time from process launch to the first test's setup and to process exit.
   Include cache validation, startup, teardown and reporting. Publish median
   and p95 for both metrics, separating cold and warm runs.
4. Run a lightweight suite, then add 100,000 unrelated tests in other files.
   Report how much first-test latency changes for full runs and for the same
   selected node ID. Repeat with uneven test durations and one large file.

For the native command on a lightweight suite, aim for a median time to first
test of **under 200 ms cold** and **under 10 ms warm**.

[MIT license](LICENSE)

[xdist]: https://pytest-xdist.readthedocs.io/en/stable/how-it-works.html
[hooks]: https://docs.pytest.org/en/stable/reference/reference.html#collection-hooks
[workers]: https://pytest-xdist.readthedocs.io/en/stable/how-to.html
[modes]: https://pytest-xdist.readthedocs.io/en/stable/distribution.html
