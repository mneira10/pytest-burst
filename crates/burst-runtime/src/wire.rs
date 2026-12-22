use serde::{Deserialize, Serialize};
use serde_json::Value;

#[derive(Clone, Copy, Debug, Default, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum RequestType {
    #[default]
    Run,
}

/// One run requested by the pytest controller. The type tag is mandatory.
#[derive(Clone, Debug, Default, Deserialize, PartialEq, Serialize)]
pub struct ControllerRequest {
    #[serde(rename = "type")]
    pub kind: RequestType,
    pub python: String,
    pub workers: usize,
    pub dist: String,
    pub testrun_uid: String,
    pub paths: Vec<String>,
    pub args: Vec<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub basetemp: Option<String>,
    #[serde(default)]
    pub maxfail: usize,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub python_files: Option<Vec<String>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub norecursedirs: Option<Vec<String>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub ignore: Option<Vec<String>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub ignore_glob: Option<Vec<String>>,
}

#[derive(Clone, Debug, Deserialize, PartialEq, Serialize)]
#[serde(tag = "type", rename_all = "snake_case")]
pub enum ControllerResponse {
    Finished {
        exitstatus: i32,
    },
    UsageError {
        message: String,
    },
    #[serde(untagged)]
    Worker {
        worker_id: String,
        #[serde(flatten)]
        event: WorkerEvent,
    },
}

#[derive(Clone, Debug, Deserialize, PartialEq, Serialize)]
#[serde(tag = "type", rename_all = "snake_case", deny_unknown_fields)]
pub enum WorkerCommand {
    Init {
        args: Vec<String>,
    },
    CollectPlacement {
        task_id: u64,
        dist: String,
        paths: Vec<String>,
    },
    RunPlacement {
        task_id: u64,
        indices: Vec<usize>,
        next_index: Option<usize>,
    },
    RunPlacementDeferred {
        task_id: u64,
        indices: Vec<usize>,
    },
    PlacementLookahead {
        task_id: u64,
        next_index: Option<usize>,
    },
    Run {
        task_id: u64,
        path: String,
    },
    RunAdaptive {
        task_id: u64,
        path: String,
    },
    ContinueBatch {
        task_id: u64,
        completed: usize,
    },
    PrepareBatch {
        task_id: u64,
        path: String,
        /// Only a recipient takes a range of its independent collection.
        #[serde(default, skip_serializing_if = "Option::is_none")]
        take: Option<(usize, usize)>,
    },
    ReleaseBatch {
        task_id: u64,
        transfer_id: u64,
        recipient: usize,
        nodeids: Vec<String>,
    },
    StartBatch {
        task_id: u64,
        nodeids: Vec<String>,
    },
    #[serde(deserialize_with = "empty_body")]
    Shutdown,
}

/// The pytest report payload is forwarded intact, including plugin-specific fields.
#[derive(Clone, Debug, Deserialize, PartialEq, Serialize)]
#[serde(tag = "type", rename_all = "snake_case", deny_unknown_fields)]
pub enum WorkerEvent {
    #[serde(deserialize_with = "empty_body")]
    Ready,
    /// Full ordered collection, with an optional placement key per occurrence.
    /// Only a subsequent RunPlacement authorizes execution.
    Placement {
        task_id: u64,
        items: Vec<(String, Option<String>)>,
        #[serde(default, skip_serializing_if = "Vec::is_empty")]
        usage_errors: Vec<String>,
    },
    Collected {
        task_id: u64,
        nodeids: Vec<String>,
    },
    Report {
        task_id: u64,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        item_index: Option<usize>,
        #[serde(deserialize_with = "report_data")]
        data: Value,
    },
    CollectReport {
        task_id: u64,
        #[serde(deserialize_with = "report_data")]
        data: Value,
    },
    Done {
        task_id: u64,
        exitstatus: i32,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        can_receive: Option<bool>,
    },
    Checkpoint {
        task_id: u64,
        completed: usize,
    },
    Prepared {
        task_id: u64,
        nodeids: Vec<String>,
        splittable: bool,
    },
    Released {
        task_id: u64,
        transfer_id: u64,
        recipient: usize,
        nodeids: Vec<String>,
    },
    Error {
        message: String,
    },
}

impl WorkerEvent {
    pub fn task_id(&self) -> Option<u64> {
        match self {
            Self::Placement { task_id, .. }
            | Self::Collected { task_id, .. }
            | Self::Report { task_id, .. }
            | Self::CollectReport { task_id, .. }
            | Self::Checkpoint { task_id, .. }
            | Self::Prepared { task_id, .. }
            | Self::Released { task_id, .. }
            | Self::Done { task_id, .. } => Some(*task_id),
            Self::Ready | Self::Error { .. } => None,
        }
    }
}

// Internally tagged unit variants normally ignore *all* other fields, even
// with deny_unknown_fields. A ready carrying a stale task ID is malformed.
fn empty_body<'de, D: serde::Deserializer<'de>>(deserializer: D) -> Result<(), D::Error> {
    #[derive(Deserialize)]
    #[serde(deny_unknown_fields)]
    struct Empty {}
    Empty::deserialize(deserializer).map(|_| ())
}

// serde_json::Value silently overwrites duplicate keys. In particular, a
// second outcome or nodeid must never change which result gets reconciled.
fn report_data<'de, D: serde::Deserializer<'de>>(deserializer: D) -> Result<Value, D::Error> {
    struct ReportData;
    impl<'de> serde::de::Visitor<'de> for ReportData {
        type Value = Value;

        fn expecting(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
            f.write_str("a pytest report object")
        }

        fn visit_map<M: serde::de::MapAccess<'de>>(self, mut map: M) -> Result<Value, M::Error> {
            let mut data = serde_json::Map::new();
            while let Some((key, value)) = map.next_entry()? {
                if data.insert(key, value).is_some() {
                    return Err(serde::de::Error::custom("duplicate report field"));
                }
            }
            Ok(Value::Object(data))
        }
    }
    deserializer.deserialize_map(ReportData)
}
