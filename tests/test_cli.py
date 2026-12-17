from __future__ import annotations

import json

import pytest

from conftest import ROOT
from telemetry_sim import cli


def test_set_and_const_overrides_are_parsed():
    overrides = cli._parse_overrides(
        ["coolant_temp.mode=inc", "coolant_temp.step=2.5", "Vehicle.Speed.max=90"],
        ['Vehicle.OBD.DTCList=["P0217"]'],
    )
    assert overrides == {
        "coolant_temp": {"mode": "inc", "step": 2.5},
        "Vehicle.Speed": {"max": 90},
        "Vehicle.OBD.DTCList": ["P0217"],
    }
    with pytest.raises(ValueError, match="FIELD.PARAM=VALUE"):
        cli._parse_overrides(["coolant_temp=inc"], [])


def test_sink_shorthand():
    assert cli._parse_sink("webhook=http://localhost:9000/ingest") == {
        "type": "webhook",
        "url": "http://localhost:9000/ingest",
    }
    assert cli._parse_sink("mqtt=broker:1884") == {"type": "mqtt", "host": "broker", "port": 1884}
    with pytest.raises(ValueError):
        cli._parse_sink("kafka")


def test_scenario_and_validate_commands_exit_codes(tmp_path):
    assert cli.main(["scenario", "energy_grid_overvoltage", "--fast", "--quiet"]) == 0
    assert cli.main(["validate", str(ROOT / "examples" / "custom_schema" / "greenhouse.json")]) == 0
    broken = tmp_path / "broken.json"
    broken.write_text(
        json.dumps({"domain": "x", "title": "x", "payload": {"a": {"$gen": "nope"}}}), encoding="utf-8"
    )
    assert cli.main(["validate", str(broken)]) == 1


def test_verify_command(tmp_path):
    alert = {
        "run_id": "r",
        "rule_id": "HOT",
        "severity": "critical",
        "device_id": "d1",
        "device_index": 0,
        "seq": 4,
        "timestamp": None,
        "message_id": None,
        "field": "t",
        "value": 120,
        "threshold": 110,
        "message": "",
        "alert_key": "k",
    }
    expected = tmp_path / "expected_alerts.jsonl"
    expected.write_text(json.dumps(alert) + "\n", encoding="utf-8")
    good, bad = tmp_path / "good.json", tmp_path / "bad.json"
    good.write_text(json.dumps([{"rule_id": "HOT", "device_id": "d1", "seq": 4}]), encoding="utf-8")
    bad.write_text(json.dumps({"reported": []}), encoding="utf-8")
    assert cli.main(["verify", "--expected", str(expected), "--reported", str(good)]) == 0
    assert cli.main(["verify", "--expected", str(expected), "--reported", str(bad)]) == 1
