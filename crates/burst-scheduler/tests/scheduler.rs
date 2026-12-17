use burst_scheduler::{Affinity, Assignment, Error, Scheduler, TaskState};
use std::sync::{Barrier, Mutex};
use std::thread;
use std::time::Duration;

fn ms(n: u64) -> Duration {
    Duration::from_millis(n)
}

fn claim(s: &mut Scheduler, worker: usize) -> Assignment {
    s.next(worker).unwrap().expect("expected an eligible file")
}

fn run(s: &mut Scheduler, worker: usize) -> u64 {
    let id = claim(s, worker).id;
    s.finish(worker, id, ms(1)).unwrap();
    id
}

#[test]
fn invalid_worker_indices_never_mutate_the_run() {
    assert!(matches!(Scheduler::new(0), Err(Error::NoWorkers)));
    let mut s = Scheduler::new(1).unwrap();
    s.enqueue(8, None, None).unwrap();
    assert_eq!(s.worker_crashed(1), Err(Error::UnknownWorker(1)));
    assert_eq!(s.next(1), Err(Error::UnknownWorker(1)));
    assert_eq!(s.finish(1, 8, ms(2)), Err(Error::UnknownWorker(1)));
    assert_eq!(run(&mut s, 0), 8);
    assert!(s.is_complete());
}

#[test]
fn cold_stream_dispatches_before_discovery_ends_and_resumes_after_idle() {
    let mut s = Scheduler::new(2).unwrap();
    assert_eq!(s.next(0), Ok(None));
    assert_eq!(s.enqueue(50, None, None), Ok(0));
    assert_eq!(claim(&mut s, 0).id, 50);
    assert_eq!(s.next(1), Ok(None));
    assert!(!s.is_complete());

    assert_eq!(s.enqueue(10, None, None), Ok(1));
    assert_eq!(run(&mut s, 1), 10);
    s.finish(0, 50, ms(2000)).unwrap();
    assert!(s.is_complete());

    for id in 0..4 {
        assert_eq!(s.enqueue(id, None, None), Ok(id as usize % 2));
    }
    assert!(!s.is_complete());
    assert_eq!(run(&mut s, 0), 0);
    assert_eq!(run(&mut s, 0), 2);
    assert_eq!(run(&mut s, 1), 1);
    assert_eq!(run(&mut s, 1), 3);
    assert!(s.is_complete());
}

#[test]
fn history_balances_remaining_duration_and_preserves_order_for_ties() {
    let mut s = Scheduler::new(2).unwrap();
    assert_eq!(s.enqueue(1, Some(ms(100)), None), Ok(0));
    assert_eq!(claim(&mut s, 0).id, 1);
    for (id, estimate) in [(9, 10), (5, 75), (2, 10), (3, 15)] {
        assert_eq!(s.enqueue(id, Some(ms(estimate)), None), Ok(1));
    }
    assert_eq!(s.enqueue(4, Some(ms(25)), None), Ok(0));
    assert_eq!(run(&mut s, 1), 5);
    assert_eq!(run(&mut s, 1), 3);
    assert_eq!(run(&mut s, 1), 9);
    assert_eq!(run(&mut s, 1), 2);
    s.finish(0, 1, ms(101)).unwrap();
    assert_eq!(run(&mut s, 0), 4);
    assert!(s.is_complete());
}

#[test]
fn partially_known_history_counts_early_files_and_prioritizes_known_costs() {
    let mut s = Scheduler::new(2).unwrap();
    assert_eq!(s.enqueue(1, None, None), Ok(0));
    assert_eq!(s.enqueue(2, Some(ms(100)), None), Ok(1));
    assert_eq!(s.enqueue(3, Some(ms(300)), None), Ok(1));
    assert_eq!(s.enqueue(4, Some(ms(5)), None), Ok(0));
    assert_eq!(run(&mut s, 0), 4);
    assert_eq!(run(&mut s, 0), 1);
    assert_eq!(run(&mut s, 1), 3);
    assert_eq!(run(&mut s, 1), 2);
    assert!(s.is_complete());
}

#[test]
fn zero_and_very_large_durations_distribute_evenly() {
    for estimate in [Duration::ZERO, Duration::MAX] {
        let mut s = Scheduler::new(2).unwrap();
        for id in 0..6 {
            assert_eq!(s.enqueue(id, Some(estimate), None), Ok(id as usize % 2));
        }
    }
}

#[test]
fn skew_causes_cold_tail_steals_without_moving_running_files() {
    let mut s = Scheduler::new(3).unwrap();
    for id in 0..7 {
        s.enqueue(id, None, None).unwrap();
    }
    assert_eq!(claim(&mut s, 0).id, 0);
    assert_eq!(claim(&mut s, 1).id, 1);
    assert_eq!(run(&mut s, 2), 2);
    assert_eq!(run(&mut s, 2), 5);
    // The second steal breaks a load tie by worker index.
    for (id, donor) in [(6, 0), (3, 0), (4, 1)] {
        assert_eq!(
            claim(&mut s, 2),
            Assignment {
                id,
                stolen_from: Some(donor)
            }
        );
        assert_eq!(s.state(id), Some(TaskState::Running { worker: 2 }));
        assert!(matches!(
            s.finish(donor, id, ms(10)),
            Err(Error::InvalidCompletion { .. })
        ));
        s.finish(2, id, ms(5)).unwrap();
    }
    assert_eq!(s.next(2), Ok(None));
    assert_eq!(s.unfinished(), [0, 1]);
    s.finish(0, 0, ms(1000)).unwrap();
    s.finish(1, 1, ms(900)).unwrap();
    assert!(s.is_complete());
}

#[test]
fn thief_chooses_highest_remaining_time_even_with_a_shorter_pending_queue() {
    let mut s = Scheduler::new(3).unwrap();
    for (id, estimate) in [300, 100, 100, 150, 175, 50, 10, 15, 5]
        .into_iter()
        .enumerate()
    {
        s.enqueue(id as u64, Some(ms(estimate)), None).unwrap();
    }
    assert_eq!(claim(&mut s, 0).id, 0);
    assert_eq!(claim(&mut s, 1).id, 3);
    for id in [4, 2, 7, 6] {
        assert_eq!(run(&mut s, 2), id);
    }
    // Worker 0 has 305 ms (one queued), worker 1 has 300 ms (two queued).
    assert_eq!(
        claim(&mut s, 2),
        Assignment {
            id: 8,
            stolen_from: Some(0)
        }
    );
    s.finish(2, 8, ms(10)).unwrap();
    assert_eq!(
        claim(&mut s, 2),
        Assignment {
            id: 1,
            stolen_from: Some(1)
        }
    );
    s.finish(2, 1, ms(100)).unwrap();
    s.finish(0, 0, ms(300)).unwrap();
    s.finish(1, 3, ms(150)).unwrap();
    assert_eq!(run(&mut s, 1), 5);
    assert!(s.is_complete());
}

#[test]
fn stealing_transfers_estimated_load_until_completion() {
    let mut s = Scheduler::new(2).unwrap();
    assert_eq!(s.enqueue(1, Some(ms(100)), None), Ok(0));
    assert_eq!(s.enqueue(2, Some(ms(200)), None), Ok(1));
    assert_eq!(s.enqueue(3, Some(ms(200)), None), Ok(0));
    assert_eq!(claim(&mut s, 0).id, 3);
    assert_eq!(run(&mut s, 1), 2);
    assert_eq!(claim(&mut s, 1).id, 1);
    // Loads are now 200 and 100. The next admission flips their order.
    assert_eq!(s.enqueue(4, Some(ms(150)), None), Ok(1));
    assert_eq!(s.enqueue(5, Some(ms(30)), None), Ok(0));
    s.finish(1, 1, ms(80)).unwrap();
    assert_eq!(s.enqueue(6, Some(ms(20)), None), Ok(1));
    s.finish(0, 3, ms(70)).unwrap();
    assert_eq!(run(&mut s, 0), 5);
    assert_eq!(run(&mut s, 1), 4);
    assert_eq!(run(&mut s, 1), 6);
    assert!(s.is_complete());
}

#[test]
fn locality_yields_to_idle_workers_after_ungrouped_work_is_exhausted() {
    let mut s = Scheduler::new(2).unwrap();
    let local = || Some(Affinity::Locality("db".into()));
    assert_eq!(s.enqueue(1, None, local()), Ok(0));
    assert_eq!(
        s.enqueue(2, None, Some(Affinity::Strict("db".into()))),
        Ok(1)
    );
    assert_eq!(s.enqueue(3, None, local()), Ok(0));
    assert_eq!(s.enqueue(4, None, None), Ok(0));
    assert_eq!(claim(&mut s, 0).id, 1);
    assert_eq!(run(&mut s, 1), 2);
    assert_eq!(run(&mut s, 1), 4);
    assert_eq!(
        claim(&mut s, 1),
        Assignment {
            id: 3,
            stolen_from: Some(0)
        }
    );
    assert_eq!(s.enqueue(5, Some(ms(300)), local()), Ok(1));
    s.finish(1, 3, ms(100)).unwrap();
    assert_eq!(run(&mut s, 1), 5);
    s.finish(0, 1, ms(200)).unwrap();
    assert!(s.is_complete());
}

#[test]
fn strict_keys_remain_pinned_before_during_and_after_execution() {
    let mut s = Scheduler::new(3).unwrap();
    let strict = || Some(Affinity::Strict("scope".into()));
    assert_eq!(s.enqueue(1, Some(ms(200)), strict()), Ok(0));
    assert_eq!(s.next(1), Ok(None));
    assert_eq!(claim(&mut s, 0).id, 1);
    assert_eq!(s.enqueue(2, Some(ms(100)), strict()), Ok(0));
    assert_eq!(s.enqueue(3, Some(ms(1)), None), Ok(1));
    // Skip the heaviest worker when all its pending work is pinned.
    assert_eq!(
        claim(&mut s, 2),
        Assignment {
            id: 3,
            stolen_from: Some(1)
        }
    );
    assert_eq!(s.next(1), Ok(None));
    s.finish(0, 1, ms(200)).unwrap();
    assert_eq!(run(&mut s, 0), 2);
    assert_eq!(s.enqueue(4, None, strict()), Ok(0));
    assert_eq!(s.next(1), Ok(None));
    s.finish(2, 3, ms(1)).unwrap();
    assert_eq!(run(&mut s, 0), 4);
    assert!(s.is_complete());
}

#[test]
fn duplicate_wrong_and_missing_reports_preserve_the_original_assignment() {
    let mut s = Scheduler::new(2).unwrap();
    assert_eq!(s.enqueue(7, None, None), Ok(0));
    assert_eq!(
        s.enqueue(7, Some(ms(9)), None),
        Err(Error::DuplicateTask(7))
    );
    assert_eq!(s.enqueue(3, None, None), Ok(1));
    assert_eq!(s.finish(0, 99, ms(9)), Err(Error::UnknownTask(99)));
    assert_eq!(
        s.finish(1, 3, ms(9)),
        Err(Error::InvalidCompletion {
            worker: 1,
            id: 3,
            state: TaskState::Queued { worker: 1 },
        })
    );
    assert_eq!(claim(&mut s, 0).id, 7);
    assert_eq!(s.next(0), Err(Error::WorkerBusy { worker: 0, id: 7 }));
    assert_eq!(s.enqueue(7, None, None), Err(Error::DuplicateTask(7)));
    assert_eq!(
        s.finish(1, 7, ms(9)),
        Err(Error::InvalidCompletion {
            worker: 1,
            id: 7,
            state: TaskState::Running { worker: 0 },
        })
    );
    assert_eq!(s.unfinished(), [3, 7]);
    s.finish(0, 7, ms(5)).unwrap();
    assert_eq!(claim(&mut s, 0).id, 3);
    let completed = TaskState::Finished {
        worker: 0,
        elapsed: ms(5),
    };
    assert_eq!(
        s.finish(0, 7, ms(9)),
        Err(Error::InvalidCompletion {
            worker: 0,
            id: 7,
            state: completed,
        })
    );
    assert_eq!(s.state(7), Some(completed));
    assert_eq!(s.enqueue(7, None, None), Err(Error::DuplicateTask(7)));
    assert_eq!(s.unfinished(), [3]);
    assert!(!s.is_complete());
    s.finish(0, 3, ms(2)).unwrap();
    assert!(s.is_complete());
}

#[test]
fn crash_after_steal_never_replays_uncertain_or_queued_work() {
    let mut s = Scheduler::new(2).unwrap();
    for id in 0..5 {
        s.enqueue(id, None, None).unwrap();
    }
    assert_eq!(claim(&mut s, 0).id, 0);
    assert_eq!(run(&mut s, 1), 1);
    assert_eq!(run(&mut s, 1), 3);
    assert_eq!(claim(&mut s, 1).id, 4);
    assert_eq!(s.worker_crashed(1), Ok(Some(4)));
    assert_eq!(s.state(4), Some(TaskState::Interrupted { worker: 1 }));
    assert_eq!(s.finish(1, 4, ms(1)), Err(Error::WorkerCrashed(1)));
    assert_eq!(s.worker_crashed(1), Err(Error::WorkerCrashed(1)));
    s.finish(0, 0, ms(10)).unwrap();
    assert_eq!(s.next(0), Ok(None));
    assert_eq!(s.enqueue(5, None, None), Err(Error::Stopped));
    assert_eq!(s.unfinished(), [2, 4]);
    assert!(!s.is_complete());
}

#[test]
fn cancel_drains_in_flight_and_an_idle_crash_also_stops_dispatch() {
    let mut s = Scheduler::new(2).unwrap();
    s.enqueue(1, None, None).unwrap();
    assert_eq!(claim(&mut s, 0).id, 1);
    s.cancel();
    s.cancel();
    assert_eq!(s.enqueue(2, None, None), Err(Error::Stopped));
    s.finish(0, 1, ms(1)).unwrap();
    assert!(s.unfinished().is_empty());
    assert!(!s.is_complete());

    let mut s = Scheduler::new(2).unwrap();
    s.enqueue(1, None, None).unwrap();
    assert_eq!(s.worker_crashed(1), Ok(None));
    assert_eq!(s.next(0), Ok(None));
    assert_eq!(s.unfinished(), [1]);
}

#[test]
fn racing_thieves_claim_the_last_queued_file_exactly_once() {
    let mut s = Scheduler::new(4).unwrap();
    for id in 0..5 {
        s.enqueue(id, None, None).unwrap();
    }
    assert_eq!(claim(&mut s, 0).id, 0);
    for worker in 1..4 {
        assert_eq!(run(&mut s, worker), worker as u64);
    }

    let scheduler = Mutex::new(s);
    let ready = Barrier::new(3);
    let winners = thread::scope(|scope| {
        let handles: Vec<_> = (1..4)
            .map(|worker| {
                let scheduler = &scheduler;
                let ready = &ready;
                scope.spawn(move || {
                    ready.wait();
                    scheduler
                        .lock()
                        .unwrap()
                        .next(worker)
                        .unwrap()
                        .map(|a| (worker, a))
                })
            })
            .collect();
        handles
            .into_iter()
            .filter_map(|h| h.join().unwrap())
            .collect::<Vec<_>>()
    });

    assert_eq!(winners.len(), 1);
    let (thief, assignment) = winners[0];
    assert_eq!(
        assignment,
        Assignment {
            id: 4,
            stolen_from: Some(0)
        }
    );
    let mut s = scheduler.into_inner().unwrap();
    assert_eq!(s.state(4), Some(TaskState::Running { worker: thief }));
    s.finish(thief, 4, ms(5)).unwrap();
    s.finish(0, 0, ms(200)).unwrap();
    assert!(s.is_complete());
}
