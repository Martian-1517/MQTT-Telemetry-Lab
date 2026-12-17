from __future__ import annotations

import random

import pytest

from conftest import T0, compile_tiny, device, tiny_schema
from telemetry_sim.builder import CompiledSchema, DeviceBuilder, SchemaError


def build(compiled, count, patches=None):
    builder = DeviceBuilder(compiled, device())
    payloads = []
    for n in range(count):
        for patch in (patches or {}).get(n + 1, []):
            builder.apply(patch)
        payload, _ = builder.build(n=n, seq=n + 1, dt=1.0, t=float(n), now=T0)
        payloads.append(payload)
    return payloads


def test_overrides_merge_parameters_and_keep_aliases():
    compiled = compile_tiny(
        {"engine": {"temp": {"$gen": "float", "as": "temp", "start": 90}}},
        alerts=[{"id": "HOT", "field": "temp", "op": ">", "value": 100}],
        overrides={"temp": {"mode": "inc", "step": 5}},
    )
    assert [p["engine"]["temp"] for p in build(compiled, 4)] == [90, 95, 100, 105]
    assert compiled.compiled_rules[0].conditions[0].field == "engine.temp"


def test_override_can_replace_a_container_or_pin_a_constant():
    compiled = compile_tiny(
        {"codes": [], "brand": "Ford", "count": {"$gen": "int", "as": "count"}},
        overrides={"codes": {"$gen": "choice", "values": [["P0217"]]}, "brand": "Tesla"},
    )
    payload = build(compiled, 1)[0]
    assert payload["codes"] == ["P0217"] and payload["brand"] == "Tesla"


def test_timeline_patch_continues_from_current_value():
    compiled = compile_tiny({"temp": {"$gen": "float", "as": "temp", "mode": "stale", "start": 50}})
    patch = compiled.build_patch("temp", {"mode": "inc", "step": 5})
    assert [p["temp"] for p in build(compiled, 5, {3: [patch]})] == [50, 50, 55, 60, 65]


@pytest.mark.parametrize(
    ("payload", "extra", "message"),
    [
        ({"a.b": 1}, {}, "may not contain '.'"),
        ({"a": {"$gen": "int", "as": "x"}, "b": {"$gen": "int", "as": "x"}}, {}, "used more than once"),
        ({"a": {"$gen": "int", "as": "seq"}}, {}, "reserved"),
        ({"a": 1}, {"overrides": {"nope": 1}}, "unknown field 'nope'"),
        ({"a": 1}, {"alerts": [{"id": "X", "field": "zzz", "op": ">", "value": 1}]}, "does not exist"),
        (
            {"a": 1},
            {"variables": {"v": 1}, "alerts": [{"id": "X", "field": "v", "op": ">", "value": 1}]},
            "variable",
        ),
        (
            {"a": {"$gen": "expr", "expr": "later + 1"}, "b": {"$gen": "int", "as": "later"}},
            {},
            "unknown name 'later'",
        ),
    ],
)
def test_schema_errors_are_reported_clearly(payload, extra, message):
    schema_extra = {key: value for key, value in extra.items() if key != "overrides"}
    with pytest.raises(SchemaError, match=message):
        CompiledSchema(tiny_schema(payload, **schema_extra), overrides=extra.get("overrides"))


def test_variables_and_expressions_derive_consistent_values():
    compiled = compile_tiny(
        {
            "amount": {"$gen": "expr", "expr": "amount"},
            "balance": {"$gen": "expr", "expr": "balance"},
        },
        variables={
            "amount": {"$gen": "float", "mode": "stale", "start": 10},
            "balance": {"$gen": "expr", "expr": "(prev.balance if seq > 1 else 100) - amount"},
        },
    )
    assert [p["balance"] for p in build(compiled, 3)] == [90, 80, 70]


def test_device_ids_from_templates_profiles_and_generators():
    compiled = compile_tiny({"a": 1}, device_id="{site}-{index:02d}", profiles=[{"site": "PUN"}])
    assert compiled.make_device_id(4, random.Random(1), compiled.profile_for(4)) == "PUN-05"
    generated = compile_tiny({"a": 1}, device_id={"$gen": "hex", "length": 6})
    device_id = generated.make_device_id(0, random.Random(1), {})
    assert len(device_id) == 6 and int(device_id, 16) >= 0
