# Adaptive work stealing

With at least two workers, both entry points can split a file in the default
`worksteal` mode. Workers start tests immediately. Once discovery has ended
and all queued files have owners, idle workers can take equal shares of
a busy worker's **unstarted** items. This works even when the idle workers
ran other files first. One pause can hand work to several of them, and every
part can split again. Each worker collects a given file at most once, so a
file can spread across all workers but never returns to an earlier one.

```sh
PYTEST_BURST_TRACE=1 burst -n 2 test_expensive.py test_tiny.py
PYTEST_BURST_SPLIT=0 burst -n 2 test_expensive.py test_tiny.py
```

Each line of trace output identifies two workers, the transfer, the number of
items released and the number already completed. Set `PYTEST_BURST_SPLIT=0` to
disable splitting while retaining whole-file stealing. For compatibility,
`PYTEST_BURST_SPLIT=1` requests the original pre-setup split when discovery
has finished with a single file at dispatch. That shortcut requires 64
eligible items and bypasses cost estimation. Multi-file runs remain adaptive.
Explicit placement modes never split files through this protocol.

## When a split pays off

A worker needs at least four completed items and four remaining. It checks
after every fourth teardown, first after at least 15 ms of execution and
then at least 50 ms apart. A busy peer or queued work can therefore delay
a split. The donor continues immediately if the coordinator declines.

- Burst uses the second shortest of the last four setup + call + teardown
  durations. One slow item cannot justify a split by itself. A share is this
  duration times the remaining count divided by the number of workers that
  would run it, rounded down to whole items.
- Idle workers are divided between the running tasks, rounded up. A donor
  takes as many of its portion as it can while every share still pays off.
- The cost includes dispatch through the original collection, the largest
  observed setup + teardown, 10 ms for coordination and an allowance for
  sending the node IDs at 50 MB/s.
- The typical item must take at least 1 ms. Each share must take at least
  50 ms and more than twice the cost. Recipients collect at the same time,
  so the cost is charged once. These are conservative
  heuristics. Uneven work, a slower second import or resource contention
  can still reduce the benefit. See [local results](../../benchmarks/studies/adaptive/README.md).

[History](../../docs/history.md) orders whole files. Live timings drive
splits even on a cold run. Only unsplit, successful files update history.

## Eligibility and limits

All workers must independently select the same ordered, unique Python
tests. Collection errors, collection skips and repeated node IDs prevent
splitting. Registered shared project fixtures, including unused ones, veto
it to cover dynamic lookup. This can disqualify an idle worker because of
a previously collected file. Shared fixture dependencies, autouse fixtures
above function scope and wider parametrization scopes also veto splitting.
Worker ID, run ID and pytest configuration metadata are allowed.

Every recipient imports the module and runs collection again. Burst cannot
prove that imports are free of side effects, that tests are independent of
module state, or that the workers see identical external resources.
Keep files whole if those assumptions do not hold.

## Worker exchange

1. `run_adaptive` starts like `run`. The donor announces its full selection
   in `collected`. A `checkpoint(task_id, completed)` pauses between items.
   The runtime verifies the count against completed teardown reports and
   requires progress since any previous checkpoint. A matching
   `continue_batch` lets the donor keep all remaining work. The explicit
   one-file shortcut instead pauses at `prepared` before any setup.
2. `release_batch(task_id, transfer_id, recipient, nodeids)` names an exact
   suffix. The donor keeps pytest's teardown lookahead, removes the suffix
   from `session.items` and echoes the fields in `released`. The coordinator
   verifies the sending process, task, transfer, recipient and ordered IDs
   before dispatching the recipient. For several recipients it repeats this
   step from the end of the queue while the donor stays paused.
3. The recipient uses the transfer ID as a fresh task ID. It receives
   `prepare_batch` with the same selector and a `take` range of zero-based
   indexes into the whole file, excluding the end.
   Its `prepared` must match the entire original selection, including the
   executed prefix. Burst revalidates the source file before release, before
   recipient dispatch and before the grants.
4. All workers require an exact `start_batch`. An adaptive donor resumes
   with its original report index and failure state. The runtime validates
   the recipient's `collected` and local report indexes separately. The
   controller counts the selection once. For a pre-setup split it receives
   the two disjoint selections. The parts can finish in any order. The
   scheduler completes the file only after a validated `done` for each.

Preparation and release acknowledgements each have a 60-second limit.
Unrelated reports and checkpoints continue during the exchange. A crash,
stale file, disagreement, duplicate acknowledgement or incomplete result
fails the run. Cancellation discards paused work. Already authorized work
can run during shutdown. **No prefix or suffix is retried.** Revalidation
covers the candidate file through the last check. It cannot detect changes
to imported dependencies or subsequent edits.
