# Opt-in worksteal batches

Set `PYTEST_BURST_SPLIT=1` for an expensive file of independent tests that
can safely be imported twice. Both entry points accept the variable.

```sh
PYTEST_BURST_SPLIT=1 burst -n 2 test_expensive.py
PYTEST_BURST_SPLIT=1 pytest -n auto --dist=worksteal test_expensive.py
```

Use `PYTEST_BURST_TRACE=1` to see the transfer. Compare against the same run
with the split variable unset. The second worker repeats collection, the
coordinator rechecks the file, and both workers wait for the handoff. Small
or import-heavy tests may take longer. The size threshold alone cannot predict
execution time.

Only worksteal with at least two workers can split. Discovery must have
finished with exactly one candidate by dispatch time. Burst never waits for
discovery to try to split a file. For 64 or more selected items, one idle
peer can take the last half. Both workers must see independent Python tests.
Registered shared project fixtures, including unused ones, veto splitting to
cover dynamic fixture lookup. Shared fixture dependencies and parametrization
above function scope also veto it, except for worker and pytest metadata.
A collection with errors, skips at collection time or repeated node IDs stays
on the donor. The normal file stream and explicit placement modes use no
batch commands.

## Worker exchange

1. `prepare_batch(task_id, path)` asks the donor to collect and pause before
   setup. Its `prepared` contains the complete ordered node IDs and eligibility.
   An ineligible file receives a single `start_batch` for the whole selection.
2. `release_batch(task_id, transfer_id, recipient, nodeids)` names an exact,
   nonempty suffix. The donor deletes it from pytest's item queue and echoes
   the fields in `released`. The coordinator checks the sending process, task,
   transfer, recipient and ordered IDs before contacting the recipient.
3. The recipient uses the transfer ID as a fresh task ID. It receives
   `prepare_batch` with the same selector and a zero-based `take_from` index,
   reports its entire independent collection, then keeps only the suffix.
   Both selections must agree in full. Burst revalidates the discovered file
   after each preparation and before recipient dispatch.
4. Each worker needs a matching `start_batch(task_id, nodeids)`. Only these
   disjoint selections enter the usual `collected`, report and `done` stream.
   Report indexes are local to each task. The scheduler completes the original
   file once both tasks finish.

Each preparation and release acknowledgement has a 60-second limit. A lost
worker, disagreement, duplicate acknowledgement or incomplete result fails
the run. Cancellation discards a paused selection. Already authorized work
may run during the normal shutdown grace period. Burst never retries either
half. Source revalidation covers the candidate file. Imported dependencies,
external state and changes after the last check remain outside that guarantee.
