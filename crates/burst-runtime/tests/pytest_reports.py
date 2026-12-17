"""Generate a single task transcript with the installed pytest serializer."""

import json
from pathlib import Path

import pytest


class Recorder:
    def pytest_collection_finish(self, session):
        self.config = session.config
        self.events = [
            {"type": "collected", "nodeids": [i.nodeid for i in session.items]}
        ]
        self.index = 0

    def pytest_runtest_logreport(self, report):
        data = self.config.hook.pytest_report_to_serializable(
            config=self.config, report=report
        )
        self.events.append({"type": "report", "data": data, "item_index": self.index})
        if report.when == "teardown":
            self.index += 1


recorder = Recorder()
status = pytest.main(["-q", "test_actual.py"], plugins=[recorder])
assert status == 1
recorder.events.append({"type": "done", "exitstatus": status})
with Path("script").open("w", encoding="utf-8") as stream:
    for event in recorder.events:
        print(json.dumps({"task_id": 1, **event}), file=stream)
