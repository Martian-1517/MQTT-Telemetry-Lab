from __future__ import annotations

from telemetry_sim.alerts import ExpectedAlert
from telemetry_sim.verify import VerifyRequest, verify_alerts


def expected(rule_id="HOT", device_id="d1", seq=5, severity="critical", message_id=None):
    return ExpectedAlert(
        run_id="r",
        rule_id=rule_id,
        severity=severity,
        device_id=device_id,
        device_index=0,
        seq=seq,
        timestamp=None,
        message_id=message_id,
        field="t",
        value=1,
        threshold=0,
        message="",
    )


def verify(alerts, reported, **kwargs):
    return verify_alerts(alerts, VerifyRequest(reported=reported, **kwargs))


def test_perfect_report_passes():
    report = verify([expected()], [{"rule_id": "HOT", "device_id": "d1", "seq": 5}])
    assert report["verdict"] == "PASS"
    assert (report["precision"], report["recall"], report["f1"]) == (1.0, 1.0, 1.0)


def test_missed_and_unexpected_alerts_fail():
    report = verify(
        [expected(), expected(device_id="d2")],
        [{"rule_id": "HOT", "device_id": "d1", "seq": 5}, {"rule_id": "COLD", "device_id": "d1"}],
    )
    assert report["verdict"] == "FAIL"
    assert (report["matched"], report["missed"], report["unexpected"]) == (1, 1, 1)
    assert report["missed_alerts"][0]["device_id"] == "d2"
    assert report["by_rule"]["COLD"]["unexpected"] == 1


def test_seq_tolerance_and_detection_delay():
    late = [{"rule_id": "HOT", "device_id": "d1", "seq": 7}]
    assert verify([expected()], late)["verdict"] == "FAIL"
    report = verify([expected()], late, seq_tolerance=2)
    assert report["verdict"] == "PASS" and report["detection_delay_payloads"] == {"mean": 2.0, "max": 2}


def test_aliases_message_ids_and_severity_filter():
    alerts = [expected(message_id="m-1"), expected(rule_id="INFO_ONLY", severity="info")]
    report = verify(
        alerts,
        [{"rule_id": "OVERHEAT", "device_id": "d1", "message_id": "m-1"}],
        rule_aliases={"OVERHEAT": "HOT"},
        min_severity="warning",
    )
    assert report["verdict"] == "PASS" and report["expected"] == 1


def test_duplicate_reports_count_as_unexpected():
    report = verify(
        [expected()], [{"rule_id": "HOT", "device_id": "d1"}, {"rule_id": "HOT", "device_id": "d1"}]
    )
    assert (report["matched"], report["unexpected"]) == (1, 1)
