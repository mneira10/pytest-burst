use burst_runtime::{ControllerRequest, ControllerResponse, WorkerCommand, WorkerEvent};
use serde_json::{json, Value};

#[test]
fn controller_request_requires_run_and_defaults_discovery_settings() {
    let mut input = json!({
        "type":"run", "python":"python3", "workers":2, "dist":"worksteal",
        "testrun_uid":"session", "paths":["src"], "args":["-k", "cart"]
    });
    let request: ControllerRequest = serde_json::from_value(input.clone()).unwrap();
    assert_eq!(request.maxfail, 0);
    assert_eq!(request.basetemp, None);
    assert_eq!(request.ignore, None);
    assert_eq!(serde_json::to_value(&request).unwrap()["type"], "run");
    input["maxfail"] = json!(2);
    input["basetemp"] = json!("/tmp/worker temp");
    input["ignore_glob"] = json!(["*_slow.py"]);
    let request: ControllerRequest = serde_json::from_value(input.clone()).unwrap();
    assert_eq!(request.maxfail, 2);
    assert_eq!(serde_json::to_value(&request).unwrap(), input);
    input["type"] = json!("init");
    assert!(serde_json::from_value::<ControllerRequest>(input.clone()).is_err());
    input.as_object_mut().unwrap().remove("type");
    assert!(serde_json::from_value::<ControllerRequest>(input).is_err());
}

#[test]
fn controller_flattens_worker_events_and_preserves_pytest_payloads() {
    for value in [
        json!({"type":"ready","worker_id":"gw0"}),
        json!({"type":"report","worker_id":"gw0","task_id":u64::MAX,"item_index":2,
            "data":{"nodeid":"x::δ","when":"call","outcome":"skipped","wasxfail":"pending",
                "longrepr":["x", 2, "⏳"], "custom":{"k":null}}}),
        json!({"type":"collect_report","worker_id":"gw1","task_id":0,"data":{"nodeid":"x","outcome":"failed"}}),
        json!({"type":"finished","exitstatus":5}),
    ] {
        let response: ControllerResponse = serde_json::from_value(value.clone()).unwrap();
        assert_eq!(serde_json::to_value(response).unwrap(), value);
    }
}

#[test]
fn commands_and_unindexed_unique_reports_are_backwards_compatible() {
    assert_eq!(
        serde_json::to_value(WorkerCommand::Shutdown).unwrap(),
        json!({"type":"shutdown"})
    );
    let report = json!({"type":"report","task_id":1,"data":{"nodeid":"x"}});
    let event = serde_json::from_value::<WorkerEvent>(report.clone()).unwrap();
    assert_eq!(serde_json::to_value(event).unwrap(), report);
    for value in [
        Value::Null,
        json!({"type":"ready","task_id":999}),
        json!({"type":"done","task_id":-1,"exitstatus":0}),
        json!({"type":"collected","task_id":1,"nodeids":[1]}),
        json!({"type":"done","task_id":1,"exitstatus":0,"junk":5}),
    ] {
        assert!(
            serde_json::from_value::<WorkerEvent>(value.clone()).is_err(),
            "{value}"
        );
    }
}

#[test]
fn rejects_ambiguous_report_objects() {
    for line in [
        r#"{"type":"report","task_id":4,"data":{"outcome":"failed","outcome":"passed"}}"#,
        r#"{"type":"report","task_id":4,"task_id":5,"data":{}}"#,
        r#"{"type":"collect_report","task_id":4,"data":null}"#,
    ] {
        assert!(serde_json::from_str::<WorkerEvent>(line).is_err(), "{line}");
    }
}
