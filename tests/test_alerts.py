from __future__ import annotations

from conftest import compile_tiny, device
from telemetry_sim.alerts import AlertEvaluator

PAYLOAD = {
    "v": {"$gen": "float", "as": "v"},
    "w": {"$gen": "float", "as": "w"},
    "flag": {"$gen": "bool", "as": "flag"},
    "label": {"$gen": "const", "as": "label", "value": "x"},
    "lat": {"$gen": "float", "as": "lat"},
    "lon": {"$gen": "float", "as": "lon"},
}


def fired(rules, payloads, profile=None):
    compiled = compile_tiny(PAYLOAD, alerts=rules)
    evaluator = AlertEvaluator(compiled.compiled_rules, device(profile), "run")
    result = []
    for seq, payload in enumerate(payloads, start=1):
        for alert in evaluator.evaluate(payload, seq=seq, timestamp=None, message_id=None):
            result.append((alert.rule_id, seq))
    return result


def rule(**kwargs):
    return {"id": "R", **kwargs}


def test_edge_trigger_raises_once_and_rearms():
    payloads = [{"v": x} for x in (1, 5, 6, 2, 7)]
    assert fired([rule(field="v", op=">", value=4)], payloads) == [("R", 2), ("R", 5)]


def test_level_trigger_raises_every_payload():
    payloads = [{"v": x} for x in (1, 5, 6, 2, 7)]
    assert fired([rule(field="v", op=">", value=4, trigger="level")], payloads) == [
        ("R", 2),
        ("R", 3),
        ("R", 5),
    ]


def test_consecutive_debounce_ignores_single_spikes():
    payloads = [{"v": x} for x in (5, 1, 5, 5, 5)]
    assert fired([rule(field="v", op=">", value=4, consecutive=2)], payloads) == [("R", 4)]


def test_null_values_are_unknown_not_normal():
    payloads = [{"v": 5}, {"v": None}, {"v": 5}]
    assert fired([rule(field="v", op=">", value=4, consecutive=2)], payloads) == [("R", 3)]


def test_compound_rules_and_delta():
    both = rule(all=[{"field": "v", "op": ">", "value": 4}, {"field": "flag", "op": "==", "value": True}])
    payloads = [{"v": 5, "flag": False}, {"v": 5, "flag": True}]
    assert fired([both], payloads) == [("R", 2)]
    jump = rule(field="v", op=">", value=3, of="delta")
    assert fired([jump], [{"v": 1}, {"v": 2}, {"v": 10}]) == [("R", 3)]


def test_value_field_numeric_strings_and_membership():
    assert fired([rule(field="v", op=">", value_field="w")], [{"v": 3, "w": 5}, {"v": 6, "w": 5}]) == [
        ("R", 2)
    ]
    assert fired([rule(field="v", op=">=", value=10)], [{"v": "9.99"}, {"v": "12.50"}]) == [("R", 2)]
    assert fired(
        [rule(field="label", op="in", value=["7995", "6051"])], [{"label": "5411"}, {"label": "7995"}]
    ) == [("R", 2)]


def test_geofence_and_profile_thresholds():
    fence = rule(
        field="lat", lon_field="lon", op="outside_geofence", center=["$profile.lat0", 0.0], radius_m=1000
    )
    payloads = [{"lat": 0.005, "lon": 0.0}, {"lat": 0.02, "lon": 0.0}, {"lat": 0.03, "lon": 0.0}]
    assert fired([fence], payloads, profile={"lat0": 0.0}) == [("R", 2)]
    limit = rule(field="v", op=">", value="$profile.limit")
    assert fired([limit], [{"v": 10}, {"v": 30}], profile={"limit": 20}) == [("R", 2)]


def test_alert_message_formatting():
    compiled = compile_tiny(
        PAYLOAD, alerts=[rule(field="v", op=">", value=4, message="v={value} > {threshold}")]
    )
    alert = AlertEvaluator(compiled.compiled_rules, device(), "run").evaluate(
        {"v": 5.5}, seq=1, timestamp="t", message_id="m"
    )[0]
    assert alert.message == "v=5.5 > 4"
    assert alert.alert_key == "dev-1|R|1"
