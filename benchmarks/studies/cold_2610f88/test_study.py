"""Regression checks for the launch-to-exit study."""

import json
from pathlib import Path

import pytest
from report import report
from cold_study import CASES, SMALL, bench


def test_native_requires_forwarded_reports(tmp_path):
    (tmp_path / "worker").write_text(
        "session\tgw0\t1\nfirst\t50\ta\nsetup\tpassed\ta\n"
        "execute\ta\ncall\tpassed\ta\nteardown\tpassed\ta\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="expected 1 controller reports, saw 0"):
        bench.validate(tmp_path, {"a"}, "burst", 1, 0, 10, 90)


@pytest.mark.parametrize(("directory", "cases"), [(".", CASES), ("repeat", SMALL)])
def test_published_tables(capsys, directory, cases):
    study = Path(__file__).parent / directory
    with (study / "raw.jsonl").open(encoding="utf-8") as stream:
        report(map(json.loads, stream), cases)
    assert capsys.readouterr().out == (study / "results.md").read_text(encoding="utf-8")
