use std::collections::{hash_map::Entry, HashMap, HashSet};

use serde_json::Value;

use crate::WorkerEvent;

/// A checkpoint retains the original report cursor and any earlier failures.
/// Only a fresh task can start a new selection with Collected.
pub(crate) struct Task {
    pub id: u64,
    phase: Phase,
    selection: Option<Selection>,
    checkpoints: Checkpoints,
}

// A placement task can pause once for lookahead. Only an adaptive batch
// accepts repeated checkpoints and needs the preceding progress cursor.
#[derive(PartialEq, Eq)]
enum Checkpoints {
    Disabled,
    Adaptive(usize),
    Placement,
}

enum Phase {
    Collecting,
    CollectingPlacement { doctest_modules: bool },
    AwaitingLookahead,
    Preparing,
    Prepared,
    Releasing,
    Released,
    Starting(Vec<String>),
    Running,
}

impl Task {
    pub fn new(id: u64) -> Self {
        Self {
            id,
            phase: Phase::Collecting,
            selection: None,
            checkpoints: Checkpoints::Disabled,
        }
    }

    pub fn adaptive(id: u64) -> Self {
        Self {
            checkpoints: Checkpoints::Adaptive(0),
            ..Self::new(id)
        }
    }

    pub fn deferred_placement(id: u64) -> Self {
        Self {
            checkpoints: Checkpoints::Placement,
            ..Self::new(id)
        }
    }

    pub fn resolve_lookahead(&mut self) -> Result<(), &'static str> {
        if !matches!(self.phase, Phase::AwaitingLookahead) {
            return Err("unexpected placement lookahead");
        }
        self.checkpoints = Checkpoints::Disabled;
        self.phase = Phase::Running;
        Ok(())
    }

    pub fn placement(id: u64, doctest_modules: bool) -> Self {
        Self {
            phase: Phase::CollectingPlacement { doctest_modules },
            ..Self::new(id)
        }
    }

    pub fn preparing(id: u64) -> Self {
        Self {
            phase: Phase::Preparing,
            ..Self::adaptive(id)
        }
    }

    pub fn paused(&self) -> bool {
        matches!(
            self.phase,
            Phase::Prepared | Phase::Released | Phase::AwaitingLookahead
        )
    }

    pub fn checkpoint(&self) -> Option<&[String]> {
        match (&self.phase, &self.selection) {
            (Phase::Prepared, Some(selection)) => Some(&selection.nodeids),
            _ => None,
        }
    }

    pub fn resume(&mut self, completed: usize) -> Result<(), &'static str> {
        if self.checkpoint().is_none() || self.checkpoints != Checkpoints::Adaptive(completed) {
            return Err("stale checkpoint");
        }
        self.phase = Phase::Running;
        Ok(())
    }

    pub fn release(&mut self, removed: &[String]) -> Result<(), &'static str> {
        // One pause can release several suffixes, each acknowledged in turn.
        if !matches!(self.phase, Phase::Prepared | Phase::Released) {
            return Err("cannot release an unprepared or started batch");
        }
        if let Some(selection) = &mut self.selection {
            // Keep the nextitem already supplied to pytest for teardown.
            if removed.is_empty()
                || removed.len() >= selection.nodeids.len() - selection.index
                || !selection.nodeids.ends_with(removed)
            {
                return Err("invalid unstarted suffix");
            }
            selection
                .nodeids
                .truncate(selection.nodeids.len() - removed.len());
        }
        self.phase = Phase::Releasing;
        Ok(())
    }

    pub fn start(&mut self, nodeids: &[String]) -> Result<(), &'static str> {
        if !matches!(self.phase, Phase::Prepared | Phase::Released) {
            return Err("cannot start batch in this phase");
        }
        if let Some(selection) = &self.selection {
            if !matches!(self.phase, Phase::Released) || selection.nodeids != nodeids {
                return Err("start differs from retained selection");
            }
            self.phase = Phase::Running;
        } else {
            self.phase = Phase::Starting(nodeids.to_vec());
        }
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
            (Phase::CollectingPlacement { doctest_modules }, WorkerEvent::Placement { .. }) => {
                let mut selection = Selection::new(&[])?;
                selection.doctest_modules = *doctest_modules;
                self.selection = Some(selection);
                self.phase = Phase::Running;
            }
            (Phase::CollectingPlacement { .. }, _) => {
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
                self.selection = Some(Selection::new(nodeids)?);
                self.phase = Phase::Running;
            }
            (Phase::Running, event) => {
                let selection = self.selection.as_mut().ok_or("missing active selection")?;
                // A placement checkpoint cannot release any part of this unit.
                // Require it at a complete item boundary, even after a skip.
                if self.checkpoints == Checkpoints::Placement
                    && selection.index + 1 == selection.nodeids.len()
                {
                    if !matches!(event, WorkerEvent::Checkpoint { completed, .. }
                        if *completed == selection.index && selection.expected == "setup")
                    {
                        return Err("expected placement checkpoint before final item".into());
                    }
                    self.phase = Phase::AwaitingLookahead;
                    return Ok(());
                }
                match event {
                    WorkerEvent::Checkpoint { completed, .. } => {
                        if !matches!(self.checkpoints, Checkpoints::Adaptive(last) if last < *completed)
                            || *completed != selection.index
                            || selection.expected != "setup"
                            || selection.nodeids.len() - selection.index < 2
                            || !selection.repeated.is_empty()
                            || !selection.collectors.is_empty()
                        {
                            return Err("invalid batch checkpoint".into());
                        }
                        self.checkpoints = Checkpoints::Adaptive(*completed);
                        self.phase = Phase::Prepared;
                    }
                    WorkerEvent::Collected { .. } | WorkerEvent::Placement { .. } => {
                        return Err("duplicate collected acknowledgement".into());
                    }
                    WorkerEvent::CollectReport { data, .. } => selection.collect_report(data)?,
                    WorkerEvent::Report {
                        data, item_index, ..
                    } => selection.report(data, *item_index)?,
                    WorkerEvent::Done { exitstatus, .. } => selection.finish(*exitstatus)?,
                    _ => return Err("unexpected event during execution".into()),
                }
            }
            (Phase::Collecting | Phase::Starting(_), _) => {
                return Err("missing collected acknowledgement".into())
            }
            _ => return Err("unexpected event before batch start".into()),
        }
        Ok(())
    }
}

// Only the two built-in file collectors can share a collection node ID.
#[derive(Clone, Copy)]
enum Collector {
    Module,
    DoctestModule,
    Complete,
}

struct Selection {
    nodeids: Vec<String>,
    repeated: HashSet<String>,
    collectors: HashMap<String, Collector>,
    index: usize,
    expected: &'static str,
    test_failed: bool,
    collection_failed: bool,
    doctest_modules: bool,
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
            collectors: HashMap::new(),
            index: 0,
            expected: "setup",
            test_failed: false,
            collection_failed: false,
            doctest_modules: false,
        })
    }

    fn collect_report(&mut self, data: &Value) -> Result<(), String> {
        if self.index != 0 || self.expected != "setup" {
            return Err("collection report after item execution started".into());
        }
        let (nodeid, outcome, _) = report_fields(data, "CollectReport")?;
        if data.get("when").is_some_and(|when| when != "collect") {
            return Err("invalid collection report phase".into());
        }
        let collector = match data.get("_burst_collector") {
            None => Collector::Complete,
            Some(tag)
                if self.doctest_modules
                    && nodeid.ends_with(".py")
                    && !nodeid.contains("::")
                    && outcome != "passed"
                    && data["$report_type"] == "CollectReport" =>
            {
                match tag.as_str() {
                    Some("Module") => Collector::Module,
                    Some("DoctestModule") => Collector::DoctestModule,
                    _ => return Err("invalid module collector".into()),
                }
            }
            _ => return Err("unexpected module collector".into()),
        };
        match self.collectors.entry(nodeid.to_owned()) {
            Entry::Vacant(entry) => {
                entry.insert(collector);
            }
            Entry::Occupied(mut entry) => match (*entry.get(), collector) {
                (Collector::Module, Collector::DoctestModule)
                | (Collector::DoctestModule, Collector::Module) => {
                    entry.insert(Collector::Complete);
                }
                _ => return Err(format!("duplicate collection report for {nodeid:?}")),
            },
        }
        self.collection_failed |= outcome == "failed";
        Ok(())
    }

    fn report(&mut self, data: &Value, item_index: Option<usize>) -> Result<(), String> {
        if data.get("_burst_collector").is_some() {
            return Err("unexpected module collector on item report".into());
        }
        let (nodeid, outcome, subtest) = report_fields(data, "TestReport")?;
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
        // Subtests are emitted inside the call. Even a failed subtest can
        // have a passing parent, whose own call report is still required.
        if subtest {
            return Ok(());
        }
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

fn report_fields<'a>(data: &'a Value, kind: &str) -> Result<(&'a str, &'a str, bool), String> {
    // Pytest's subtests serializer uses a different tag and spelling from
    // the generic serializer. With -p no:subtests unittest emits both tags.
    let subtest = kind == "TestReport" && data["_report_type"] == "SubTestReport";
    if subtest {
        let context = data["_subtest.context"]
            .as_object()
            .ok_or("missing subtest context")?;
        if data["when"] != "call"
            || data
                .get("$report_type")
                .is_some_and(|v| v != "SubtestReport")
            || context.len() != 2
            || !matches!(context.get("msg"), Some(Value::Null | Value::String(_)))
            || !context.get("kwargs").is_some_and(Value::is_object)
            || data
                .get("wasxfail")
                .is_some_and(|v| !v.is_string() || data["outcome"] == "failed")
        {
            return Err("invalid subtest report".into());
        }
    } else if data.get("_subtest.context").is_some()
        || ["_report_type", "$report_type"]
            .iter()
            .any(|key| data.get(key).is_some_and(|value| value != kind))
    {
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
    Ok((nodeid, outcome, subtest))
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn selected() -> Task {
        let mut task = Task::adaptive(7);
        task.accept(&WorkerEvent::Collected {
            task_id: 7,
            nodeids: ["a", "b", "c", "d"].map(String::from).into(),
        })
        .unwrap();
        task
    }

    fn report(node: &str, when: &str, outcome: &str) -> WorkerEvent {
        WorkerEvent::Report {
            task_id: 7,
            item_index: None,
            data: json!({"nodeid": node, "when": when, "outcome": outcome}),
        }
    }

    fn checkpoint(completed: usize) -> WorkerEvent {
        WorkerEvent::Checkpoint {
            task_id: 7,
            completed,
        }
    }

    #[test]
    fn placement_checkpoint_requires_complete_reports_and_only_accepts_lookahead() {
        let mut task = Task::deferred_placement(7);
        task.accept(&WorkerEvent::Collected {
            task_id: 7,
            nodeids: vec!["first".into(), "last".into()],
        })
        .unwrap();
        assert!(task.resolve_lookahead().is_err());
        task.accept(&report("first", "setup", "failed")).unwrap();
        assert!(task.accept(&checkpoint(1)).is_err()); // Missing teardown.
        task.accept(&report("first", "teardown", "passed")).unwrap();
        let setup = report("last", "setup", "skipped");
        assert!(task.accept(&setup).is_err());
        assert!(task.accept(&checkpoint(0)).is_err());
        task.accept(&checkpoint(1)).unwrap();
        assert!(task.paused());
        assert!(task.checkpoint().is_none());
        assert!(task.release(&["last".into()]).is_err());
        assert!(task.resume(1).is_err());
        assert!(task.start(&["last".into()]).is_err());
        assert!(task.accept(&setup).is_err());
        assert!(task.accept(&checkpoint(1)).is_err());
        task.resolve_lookahead().unwrap();
        assert!(task.resolve_lookahead().is_err());
        assert!(task.accept(&checkpoint(1)).is_err());
        task.accept(&setup).unwrap();
        task.accept(&report("last", "teardown", "passed")).unwrap();
        let done = |exitstatus| WorkerEvent::Done {
            task_id: 7,
            exitstatus,
            can_receive: None,
        };
        assert!(task.accept(&done(0)).is_err());
        task.accept(&done(1)).unwrap();
    }

    #[test]
    fn only_doctest_placement_accepts_one_report_per_module_collector() {
        let placement = |enabled| {
            let mut task = Task::placement(7, enabled);
            task.accept(&WorkerEvent::Placement {
                task_id: 7,
                items: vec![],
                usage_errors: vec![],
            })
            .unwrap();
            task
        };
        let event = |data| WorkerEvent::CollectReport { task_id: 7, data };
        let module = json!({
            "$report_type": "CollectReport", "nodeid": "test_broken.py",
            "_burst_collector": "Module", "outcome": "failed",
        });
        let mut doctest = module.clone();
        doctest["_burst_collector"] = json!("DoctestModule");
        doctest["outcome"] = json!("skipped");
        let mut plain = module.clone();
        plain.as_object_mut().unwrap().remove("_burst_collector");
        for (first, second) in [(&module, &doctest), (&doctest, &module)] {
            let mut task = placement(true);
            task.accept(&event(first.clone())).unwrap();
            assert!(task.accept(&event(first.clone())).is_err());
            let mut changed = first.clone();
            changed["outcome"] = second["outcome"].clone();
            assert!(task.accept(&event(changed)).is_err());
            assert!(task.accept(&event(plain.clone())).is_err());
            task.accept(&event(second.clone())).unwrap();
            assert!(task.accept(&event(first.clone())).is_err());
            assert!(task.accept(&event(second.clone())).is_err());
            task.accept(&WorkerEvent::Done {
                task_id: 7,
                exitstatus: 2,
                can_receive: None,
            })
            .unwrap();
        }
        let mut task = placement(true);
        task.accept(&event(plain.clone())).unwrap();
        assert!(task.accept(&event(plain)).is_err());
        assert!(task.accept(&event(module.clone())).is_err());
        assert!(placement(false).accept(&event(module.clone())).is_err());
        assert!(selected().accept(&event(doctest.clone())).is_err());
        let mut item = report("a", "setup", "passed");
        if let WorkerEvent::Report { data, .. } = &mut item {
            data["_burst_collector"] = json!("DoctestModule");
        }
        assert!(selected().accept(&item).is_err());
        for (key, value) in [
            ("_burst_collector", json!("Other")),
            ("_burst_collector", json!(null)),
            ("_burst_collector", json!(1)),
            ("nodeid", json!("test.txt")),
            ("nodeid", json!("test.py::fake.py")),
            ("outcome", json!("passed")),
            ("when", json!("setup")),
            ("$report_type", json!("TestReport")),
        ] {
            let mut bad = doctest.clone();
            bad[key] = value;
            assert!(placement(true).accept(&event(bad)).is_err(), "{key}");
        }
    }

    fn subtest() -> Value {
        json!({
            "_report_type": "SubTestReport", "nodeid": "a", "when": "call",
            "outcome": "passed", "_subtest.context": {"msg": null, "kwargs": {"i": 0}},
        })
    }

    #[test]
    fn subtests_require_the_current_occurrence_and_one_parent_call() {
        let mut selection = Selection::new(&["a".into(), "a".into()]).unwrap();
        let phase = |when: &str| json!({"$report_type": "TestReport", "nodeid": "a", "when": when, "outcome": "passed"});
        let sub = subtest();
        assert!(selection.report(&sub, Some(0)).is_err());
        for i in 0..2 {
            selection.report(&phase("setup"), Some(i)).unwrap();
            assert!(selection.report(&sub, None).is_err());
            assert!(selection.report(&sub, Some(1 - i)).is_err());
            selection.report(&sub, Some(i)).unwrap();
            selection.report(&sub, Some(i)).unwrap();
            assert!(selection.report(&phase("teardown"), Some(i)).is_err());
            assert!(selection.finish(0).is_err());
            let mut extra = sub.clone();
            extra["_subtest.context"] = json!({"msg": "case", "kwargs": {"i": "1"}});
            if i == 0 {
                extra["outcome"] = json!("skipped");
                extra["wasxfail"] = json!("known issue");
            } else {
                extra["outcome"] = json!("failed");
            }
            selection.report(&extra, Some(i)).unwrap();
            selection.report(&phase("call"), Some(i)).unwrap();
            assert!(selection.report(&phase("call"), Some(i)).is_err());
            assert!(selection.report(&sub, Some(i)).is_err());
            selection.report(&phase("teardown"), Some(i)).unwrap();
        }
        assert!(selection.report(&sub, Some(1)).is_err());
        assert!(selection.finish(0).is_err());
        selection.finish(1).unwrap();
    }

    #[test]
    fn rejects_unexpected_or_malformed_subtests() {
        let mut task = selected();
        let event = |data| WorkerEvent::Report {
            task_id: 7,
            item_index: Some(0),
            data,
        };
        assert!(task
            .accept(&WorkerEvent::CollectReport {
                task_id: 7,
                data: subtest()
            })
            .is_err());
        let mut setup = subtest();
        setup["when"] = json!("setup");
        assert!(task.accept(&event(setup)).is_err());
        for outcome in ["failed", "skipped"] {
            let mut stopped = selected();
            stopped.accept(&report("a", "setup", outcome)).unwrap();
            assert!(stopped.accept(&event(subtest())).is_err());
        }
        task.accept(&report("a", "setup", "passed")).unwrap();
        assert!(task
            .accept(&WorkerEvent::Report {
                task_id: 6,
                item_index: Some(0),
                data: subtest(),
            })
            .is_err());
        for (key, value) in [
            ("nodeid", json!("b")),
            ("when", json!("teardown")),
            ("outcome", json!("unknown")),
            ("_report_type", json!("TestReport")),
            ("_report_type", json!("SubtestReport")),
            ("$report_type", json!("TestReport")),
            ("$report_type", json!("Other")),
            ("_subtest.context", Value::Null),
            ("_subtest.context", json!({"kwargs": {}})),
            ("_subtest.context", json!({"msg": null})),
            ("_subtest.context", json!({"msg": 0, "kwargs": {}})),
            ("_subtest.context", json!({"msg": null, "kwargs": []})),
            (
                "_subtest.context",
                json!({"msg": null, "kwargs": {}, "extra": true}),
            ),
            ("wasxfail", json!(false)),
        ] {
            let mut bad = subtest();
            bad[key] = value;
            assert!(task.accept(&event(bad.clone())).is_err(), "{bad}");
        }
        for key in ["_report_type", "_subtest.context"] {
            let mut bad = subtest();
            bad.as_object_mut().unwrap().remove(key);
            assert!(task.accept(&event(bad)).is_err());
        }
        let mut hidden = subtest();
        hidden["outcome"] = json!("failed");
        hidden["wasxfail"] = json!("hidden failure");
        assert!(task.accept(&event(hidden)).is_err());
        task.accept(&event(subtest())).unwrap();
        assert!(task.accept(&checkpoint(1)).is_err());
    }

    #[test]
    fn checkpoints_require_fresh_progress_and_finished_teardown() {
        let mut task = selected();
        assert!(task.accept(&checkpoint(0)).is_err());
        task.accept(&report("a", "setup", "skipped")).unwrap();
        assert!(task.accept(&checkpoint(1)).is_err());
        task.accept(&report("a", "teardown", "passed")).unwrap();
        assert!(task.accept(&checkpoint(2)).is_err());
        task.accept(&checkpoint(1)).unwrap();
        assert!(task.accept(&report("b", "setup", "passed")).is_err());
        assert!(task.resume(2).is_err());
        task.resume(1).unwrap();
        assert!(task.accept(&checkpoint(1)).is_err());
        assert!(task.release(&["d".into()]).is_err());
    }

    #[test]
    fn release_keeps_lookahead_report_cursor_and_failures() {
        let mut task = selected();
        task.accept(&report("a", "setup", "failed")).unwrap();
        task.accept(&report("a", "teardown", "passed")).unwrap();
        task.accept(&checkpoint(1)).unwrap();
        assert!(task.release(&["b".into(), "c".into(), "d".into()]).is_err());
        assert!(task.release(&["c".into()]).is_err());
        let suffix = vec!["c".into(), "d".into()];
        let retained = ["a".into(), "b".into()];
        task.release(&suffix).unwrap();
        assert!(task.start(&retained).is_err());
        task.accept(&WorkerEvent::Released {
            task_id: 7,
            transfer_id: 9,
            recipient: 1,
            nodeids: suffix,
        })
        .unwrap();
        assert!(task.resume(1).is_err());
        assert!(task.start(&["b".into()]).is_err());
        assert!(task.release(&["b".into()]).is_err()); // Already the lookahead.
        task.start(&retained).unwrap();
        assert!(task.accept(&report("a", "setup", "passed")).is_err());
        for when in ["setup", "call", "teardown"] {
            task.accept(&report("b", when, "passed")).unwrap();
        }
        assert!(task.accept(&report("c", "setup", "passed")).is_err());
        let done = |exitstatus| WorkerEvent::Done {
            task_id: 7,
            exitstatus,
            can_receive: Some(true),
        };
        assert!(task.accept(&done(0)).is_err());
        task.accept(&done(1)).unwrap();
    }

    #[test]
    fn one_pause_can_release_several_suffixes_and_a_later_one_more() {
        let mut task = Task::adaptive(7);
        let nodeids = ["a", "b", "c", "d", "e", "f"].map(String::from);
        task.accept(&WorkerEvent::Collected {
            task_id: 7,
            nodeids: nodeids.to_vec(),
        })
        .unwrap();
        let release = |task: &mut Task, range: std::ops::Range<usize>| {
            task.release(&nodeids[range.clone()]).unwrap();
            assert!(task.release(&nodeids[range.clone()]).is_err()); // Unacknowledged.
            task.accept(&WorkerEvent::Released {
                task_id: 7,
                transfer_id: 9,
                recipient: 1,
                nodeids: nodeids[range].to_vec(),
            })
            .unwrap();
        };
        let run = |task: &mut Task, node: &str| {
            for when in ["setup", "call", "teardown"] {
                task.accept(&report(node, when, "passed")).unwrap();
            }
        };
        run(&mut task, "a");
        task.accept(&checkpoint(1)).unwrap();
        release(&mut task, 5..6);
        release(&mut task, 4..5);
        task.start(&nodeids[..4]).unwrap();
        assert!(task.accept(&checkpoint(1)).is_err()); // Needs new progress.
        run(&mut task, "b");
        task.accept(&checkpoint(2)).unwrap();
        release(&mut task, 3..4);
        task.start(&nodeids[..3]).unwrap();
        run(&mut task, "c");
        task.accept(&WorkerEvent::Done {
            task_id: 7,
            exitstatus: 0,
            can_receive: Some(true),
        })
        .unwrap();
    }
}
