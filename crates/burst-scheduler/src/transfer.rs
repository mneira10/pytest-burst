//! Ownership of one batch transfer, independent of file scheduling.
//! The caller must choose disjoint batches, unique transfer IDs and eligible
//! workers. This module neither splits files nor decides when to do so.

use std::collections::HashSet;
use std::fmt;

/// A message produced by removing the batch from the donor's queue.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub struct Release {
    id: u64,
    donor: usize,
    recipient: usize,
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
enum Phase {
    Queued,
    InTransit,
    Acknowledged,
    Started,
    Failed,
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum TransferError {
    InvalidBatch,
    InvalidRelease,
    UnexpectedAcknowledgement,
    NotOwner,
    CollectionMismatch,
    Failed,
}

impl fmt::Display for TransferError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(match self {
            Self::InvalidBatch => {
                "transfer requires distinct workers and unique, nonempty node IDs"
            }
            Self::InvalidRelease => "only the donor can release a queued batch",
            Self::UnexpectedAcknowledgement => "unexpected batch release acknowledgement",
            Self::NotOwner => "worker cannot start this batch",
            Self::CollectionMismatch => "collected node IDs differ from the batch",
            Self::Failed => "batch transfer has failed",
        })
    }
}

impl std::error::Error for TransferError {}

/// Only a successful [`Self::start`] authorizes execution, at most once.
#[derive(Debug)]
pub struct BatchTransfer {
    release: Release,
    nodes: Vec<String>,
    phase: Phase,
}

impl BatchTransfer {
    pub fn new(
        id: u64,
        donor: usize,
        recipient: usize,
        nodes: Vec<String>,
    ) -> Result<Self, TransferError> {
        let mut seen = HashSet::new();
        if donor == recipient
            || nodes.is_empty()
            || nodes
                .iter()
                .any(|node| node.is_empty() || !seen.insert(node))
        {
            return Err(TransferError::InvalidBatch);
        }
        Ok(Self {
            release: Release {
                id,
                donor,
                recipient,
            },
            nodes,
            phase: Phase::Queued,
        })
    }

    /// Model the donor atomically removing an unstarted batch. Neither
    /// worker can start it while the resulting message is in flight.
    pub fn release(&mut self, worker: usize) -> Result<Release, TransferError> {
        if worker != self.release.donor || self.phase != Phase::Queued {
            return Err(TransferError::InvalidRelease);
        }
        self.phase = Phase::InTransit;
        Ok(self.release)
    }

    /// Deliver the donor's message. Ignore stale or duplicate messages
    /// without issuing another right to start.
    pub fn acknowledge(&mut self, message: Release) -> Result<(), TransferError> {
        if message != self.release || self.phase != Phase::InTransit {
            return Err(TransferError::UnexpectedAcknowledgement);
        }
        self.phase = Phase::Acknowledged;
        Ok(())
    }

    /// Reconstruct a release from the donor's wire acknowledgement. Use the
    /// sender's pool index, never a donor identity supplied in the message.
    pub fn acknowledge_removal(
        &mut self,
        id: u64,
        donor: usize,
        recipient: usize,
        removed: &[String],
    ) -> Result<(), TransferError> {
        if removed != self.nodes {
            self.phase = Phase::Failed;
            return Err(TransferError::CollectionMismatch);
        }
        self.acknowledge(Release {
            id,
            donor,
            recipient,
        })
    }

    /// The recipient must independently collect exactly the selected node
    /// IDs in order. A mismatch permanently fails the transfer.
    pub fn start(&mut self, worker: usize, collected: &[String]) -> Result<(), TransferError> {
        match self.phase {
            Phase::Queued if worker == self.release.donor => {}
            Phase::Acknowledged if worker == self.release.recipient => {}
            Phase::Failed => return Err(TransferError::Failed),
            _ => return Err(TransferError::NotOwner),
        }
        if collected != self.nodes {
            self.phase = Phase::Failed;
            return Err(TransferError::CollectionMismatch);
        }
        self.phase = Phase::Started;
        Ok(())
    }

    /// Losing either participant makes ownership uncertain. Even a late
    /// acknowledgement must never restore eligibility.
    pub fn worker_crashed(&mut self, worker: usize) {
        if worker == self.release.donor || worker == self.release.recipient {
            self.phase = Phase::Failed;
        }
    }
}
