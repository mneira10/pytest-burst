use std::collections::HashSet;

use serde_json::Value;

use crate::WorkerEvent;

/// A task either runs directly or pauses after collection for authorization.
/// In both cases only Collected starts the ordinary report reconciliation.
pub(crate) struct Task {
    pub id: u64,
    phase: Phase,
}

enum Phase {
    Collecting,
    CollectingPlacement,
    Preparing,
    Prepared,
    Releasing,
    Released,
    Starting(Vec<String>),
    Running(Selection),
}

impl Task {
    pub fn new(id: u64) -> Self {
        Self {
            id,
            phase: Phase::Collecting,
        }
    }

    pub fn placement(id: u64) -> Self {
        Self {
            id,
            phase: Phase::CollectingPlacement,
        }
    }

    pub fn preparing(id: u64) -> Self {
        Self {
            id,
            phase: Phase::Preparing,
        }
    }

    pub fn paused(&self) -> bool {
        matches!(self.phase, Phase::Prepared | Phase::Released)
    }

    pub fn release(&mut self) -> Result<(), &'static str> {
        if !matches!(self.phase, Phase::Prepared) {
            return Err("cannot release an unprepared or started batch");
        }
        self.phase = Phase::Releasing;
        Ok(())
    }

    pub fn start(&mut self, nodeids: &[String]) -> Result<(), &'static str> {
        if !self.paused() {
            return Err("cannot start batch in this phase");
        }
        self.phase = Phase::Starting(nodeids.to_vec());
        Ok(())
    }

    pub fn accept(&mut self, event: &WorkerEvent) -> Result<(), String> {
        if event.task_id() != Some(self.id) {
            return Err(format!(
                "stale or misrouted event for task {:?}, expected {}",
                event.task_id(),
                self.id
            ));
        }
        match (&mut self.phase, event) {
            // A placement manifest permits collection reports and completion
            // only. Executing an item requires a separate unit assignment.
            (Phase::CollectingPlacement, WorkerEvent::Placement { .. }) => {
                self.phase = Phase::Running(Selection::new(&[])?);
            }
            (Phase::CollectingPlacement, _) => {
                return Err("missing placement acknowledgement".into());
            }
            (Phase::Preparing, WorkerEvent::Prepared { .. }) => self.phase = Phase::Prepared,
            (Phase::Releasing, WorkerEvent::Released { .. }) => self.phase = Phase::Released,
            (_, WorkerEvent::Prepared { .. } | WorkerEvent::Released { .. }) => {
                return Err("unexpected or duplicate batch acknowledgement".into());
            }
            (Phase::Starting(expected), WorkerEvent::Collected { nodeids, .. })
                if expected != nodeids =>
            {
                return Err("collection differs from authorized batch".into());
            }
            (Phase::Collecting | Phase::Starting(_), WorkerEvent::Collected { nodeids, .. }) => {
                self.phase = Phase::Running(Selection::new(nodeids)?);
            }
            (Phase::Running(_), WorkerEvent::Collected { .. } | WorkerEvent::Placement { .. }) => {
                return Err("duplicate collected acknowledgement".into());
            }
            (Phase::Running(selection), WorkerEvent::CollectReport { data, .. }) => {
                selection.collect_report(data)?;
            }
            (
                Phase::Running(selection),
                WorkerEvent::Report {
                    data, item_index, ..
                },
            ) => {
                selection.report(data, *item_index)?;
            }
            (Phase::Running(selection), WorkerEvent::Done { exitstatus, .. }) => {
                selection.finish(*exitstatus)?;
            }
            (Phase::Collecting | Phase::Starting(_), _) => {
                return Err("missing collected acknowledgement".into())
            }
            _ => return Err("unexpected event before batch start".into()),
        }
        Ok(())
    }
}

struct Selection {
    nodeids: Vec<String>,
    repeated: HashSet<String>,
    collectors: HashSet<String>,
    index: usize,
    expected: &'static str,
    test_failed: bool,
    collection_failed: bool,
}

impl Selection {
    fn new(nodeids: &[String]) -> Result<Self, String> {
        let mut seen = HashSet::new();
        let mut repeated = HashSet::new();
        for nodeid in nodeids {
            if nodeid.is_empty() {
                return Err("empty selected node ID".into());
            }
            if !seen.insert(nodeid) {
                repeated.insert(nodeid.clone());
            }
        }
        Ok(Self {
            nodeids: nodeids.to_vec(),
            repeated,
            collectors: HashSet::new(),
            index: 0,
            expected: "setup",
            test_failed: false,
            collection_failed: false,
        })
    }

    fn collect_report(&mut self, data: &Value) -> Result<(), String> {
        if self.index != 0 || self.expected != "setup" {
            return Err("collection report after item execution started".into());
        }
        let (nodeid, outcome) = report_fields(data, "CollectReport")?;
        if data.get("when").is_some_and(|when| when != "collect") {
            return Err("invalid collection report phase".into());
        }
        if !self.collectors.insert(nodeid.to_owned()) {
            return Err(format!("duplicate collection report for {nodeid:?}"));
        }
        self.collection_failed |= outcome == "failed";
        Ok(())
    }

    fn report(&mut self, data: &Value, item_index: Option<usize>) -> Result<(), String> {
        let (nodeid, outcome) = report_fields(data, "TestReport")?;
        let expected = self
            .nodeids
            .get(self.index)
            .ok_or_else(|| format!("extra or duplicate report for {nodeid:?}"))?;
        if expected != nodeid {
            return Err(format!(
                "unexpected report for {nodeid:?}, expected {expected:?}"
            ));
        }
        if item_index.is_some_and(|i| i != self.index)
            || (item_index.is_none() && self.repeated.contains(nodeid))
        {
            return Err(format!(
                "ambiguous or stale item_index {item_index:?} for {nodeid:?}, expected {}",
                self.index
            ));
        }
        let when = data
            .get("when")
            .and_then(Value::as_str)
            .ok_or("missing report phase")?;
        if when != self.expected {
            return Err(format!(
                "missing, duplicate or out-of-order report for {nodeid:?}: expected {}, got {when:?}",
                self.expected
            ));
        }
        self.test_failed |= outcome == "failed";
        self.expected = match when {
            "setup" if outcome == "passed" => "call",
            "setup" | "call" => "teardown",
            "teardown" => {
                self.index += 1;
                "setup"
            }
            _ => return Err(format!("unknown report phase {when:?}")),
        };
        Ok(())
    }

    fn finish(&self, status: i32) -> Result<(), String> {
        if let Some(nodeid) = self.nodeids.get(self.index) {
            return Err(format!(
                "missing {} report for {nodeid:?} at item_index {}",
                self.expected, self.index
            ));
        }
        let consistent = match status {
            0 => !self.test_failed && !self.collection_failed,
            1 => self.test_failed || self.collection_failed,
            2 => self.collection_failed,
            // A selector in a module that failed to import produces both a
            // failed CollectReport and pytest's "found no collectors" error.
            4 => self.nodeids.is_empty(),
            5 => self.nodeids.is_empty() && !self.collection_failed,
            _ => false,
        };
        if !consistent {
            return Err(format!(
                "exitstatus {status} inconsistent with worker reports"
            ));
        }
        Ok(())
    }
}

fn report_fields<'a>(data: &'a Value, kind: &str) -> Result<(&'a str, &'a str), String> {
    if data.get("_report_type").is_some_and(|value| value != kind) {
        return Err(format!("expected {kind} data"));
    }
    let nodeid = data
        .get("nodeid")
        .and_then(Value::as_str)
        .ok_or("missing report nodeid")?;
    let outcome = data
        .get("outcome")
        .and_then(Value::as_str)
        .ok_or("missing report outcome")?;
    if !matches!(outcome, "passed" | "failed" | "skipped") {
        return Err(format!("invalid report outcome {outcome:?}"));
    }
    Ok((nodeid, outcome))
}
