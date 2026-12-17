use burst_scheduler::transfer::{BatchTransfer, TransferError};

fn nodes() -> Vec<String> {
    vec![
        "test_big.py::test_a[0]".into(),
        "test_big.py::test_a[1]".into(),
    ]
}

fn batch(id: u64) -> BatchTransfer {
    BatchTransfer::new(id, 0, 1, nodes()).unwrap()
}

#[test]
fn ambiguous_batches_are_rejected() {
    assert!(BatchTransfer::new(1, 0, 0, nodes()).is_err());
    assert!(BatchTransfer::new(1, 0, 1, vec![]).is_err());
    assert!(BatchTransfer::new(1, 0, 1, vec!["x".into(), "x".into()]).is_err());
}

#[test]
fn a_started_batch_cannot_be_released_or_started_again() {
    let mut b = batch(42);
    b.start(0, &nodes()).unwrap();
    assert_eq!(b.release(0), Err(TransferError::InvalidRelease));
    for worker in [0, 1] {
        assert_eq!(b.start(worker, &nodes()), Err(TransferError::NotOwner));
    }
}

#[test]
fn delayed_stale_and_duplicate_acks_allow_only_one_recipient_execution() {
    let mut b = batch(42);
    assert_eq!(b.start(1, &nodes()), Err(TransferError::NotOwner));
    assert_eq!(b.release(1), Err(TransferError::InvalidRelease));
    let message = b.release(0).unwrap();
    let stale = batch(41).release(0).unwrap();
    assert_eq!(
        b.acknowledge(stale),
        Err(TransferError::UnexpectedAcknowledgement)
    );
    for worker in [0, 1] {
        assert_eq!(b.start(worker, &nodes()), Err(TransferError::NotOwner));
    }
    b.acknowledge(message).unwrap();
    assert_eq!(
        b.acknowledge(message),
        Err(TransferError::UnexpectedAcknowledgement)
    );
    assert_eq!(b.start(0, &nodes()), Err(TransferError::NotOwner));
    b.start(1, &nodes()).unwrap();
    assert_eq!(
        b.acknowledge(message),
        Err(TransferError::UnexpectedAcknowledgement)
    );
    assert_eq!(b.start(1, &nodes()), Err(TransferError::NotOwner));
}

#[test]
fn changed_collection_fails_closed() {
    let mut b = batch(42);
    let message = b.release(0).unwrap();
    b.acknowledge(message).unwrap();
    let mut changed = nodes();
    changed[1] = "test_big.py::test_a[2]".into();
    assert_eq!(b.start(1, &changed), Err(TransferError::CollectionMismatch));
    for worker in [0, 1] {
        assert_eq!(b.start(worker, &nodes()), Err(TransferError::Failed));
    }
}

#[test]
fn either_participant_crashing_before_or_after_ack_prevents_execution() {
    for worker in [0, 1] {
        for delivered in [false, true] {
            let mut b = batch(42);
            let message = b.release(0).unwrap();
            if delivered {
                b.acknowledge(message).unwrap();
            }
            b.worker_crashed(worker);
            assert_eq!(
                b.acknowledge(message),
                Err(TransferError::UnexpectedAcknowledgement)
            );
            for owner in [0, 1] {
                assert_eq!(b.start(owner, &nodes()), Err(TransferError::Failed));
            }
        }
    }
}
