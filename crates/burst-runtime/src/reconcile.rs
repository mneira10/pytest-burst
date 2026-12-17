use std::collections::HashSet;

use serde_json::Value;

use crate::WorkerEvent;

/// One file stays on one worker until Done. pytest runs the selected items in
/// collection order, so only the current item can have an incomplete report.
pub(crate) struct Task {
    pub id: u64,
    selection: Option<Selection>,
}

impl Task {
    pub fn new(id: u64) -> Self {
        Self {
            id,
            selection: None,
        }
    }

    pub fn accept(&mut self, event: &WorkerEvent) -> Result<(), String> {
        if event.task_id() != Some(self.id) {
            return Err(format!(
                "stale or misrouted event for task {:?}, expected {}",
                event.task_id(),
                self.id
            ));
        }
        if let WorkerEvent::Collected { nodeids, .. } = event {
            if self.selection.is_some() {
                return Err("duplicate collected acknowledgement".into());
            }
            self.selection = Some(Selection::new(nodeids)?);
            return Ok(());
        }
        let selection = self
            .selection
            .as_mut()
            .ok_or("missing collected acknowledgement")?;
        match event {
            WorkerEvent::CollectReport { data, .. } => selection.collect_report(data),
            WorkerEvent::Report {
                data, item_index, ..
            } => selection.report(data, *item_index),
            WorkerEvent::Done { exitstatus, .. } => selection.finish(*exitstatus),
            _ => Err("unexpected event during task".into()),
        }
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
            4 | 5 => self.nodeids.is_empty() && !self.collection_failed,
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
