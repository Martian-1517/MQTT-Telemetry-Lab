from __future__ import annotations

import json

from conftest import ROOT


async def test_health_schemas_and_sample(client):
    health = (await client.get("/health")).json()
    assert health["status"] == "ok" and health["schemas"] == 8
    schemas = (await client.get("/api/v1/schemas")).json()
    assert {s["domain"] for s in schemas["schemas"]} >= {"bank", "flight", "school", "construction"}
    sample = (await client.get("/api/v1/schemas/bank/sample", params={"count": 2, "seed": 1})).json()
    assert len(sample["payloads"]) == 2 and "TransactionId" in sample["payloads"][0]
    fields = (await client.get("/api/v1/schemas/vehicle/fields")).json()["fields"]
    assert any(f.get("alias") == "coolant_temp" for f in fields)


async def test_run_alerts_verify_and_files(client):
    body = {
        "domain": "vehicle",
        "devices": 2,
        "limit": 12,
        "period": 0,
        "seed": 5,
        "sinks": ["csv"],
        "timeline": [{"at": 3, "field": "coolant_temp", "devices": [1], "set": {"mode": "inc", "step": 10}}],
    }
    response = await client.post("/api/v1/runs", params={"wait": "true"}, json=body)
    assert response.status_code == 200
    run = response.json()
    assert run["status"] == "completed" and run["links"]["stream"].startswith("ws://")
    alerts = (await client.get(f"/api/v1/runs/{run['run_id']}/alerts")).json()["alerts"]
    assert [(a["rule_id"], a["device_index"]) for a in alerts] == [("ENGINE_OVERHEAT", 1)]

    report = [{"rule_id": a["rule_id"], "device_id": a["device_id"], "seq": a["seq"]} for a in alerts]
    verdict = (await client.post(f"/api/v1/runs/{run['run_id']}/verify", json={"reported": report})).json()
    assert verdict["verdict"] == "PASS"
    verdict = (await client.post(f"/api/v1/runs/{run['run_id']}/verify", json={"reported": []})).json()
    assert verdict["verdict"] == "FAIL" and verdict["missed"] == 1

    files = (await client.get(f"/api/v1/runs/{run['run_id']}/files")).json()["files"]
    assert {f["name"] for f in files} == {
        "payloads.csv",
        "alerts.csv",
        "manifest.json",
        "expected_alerts.jsonl",
    }
    csv = await client.get(f"/api/v1/runs/{run['run_id']}/files/payloads.csv")
    assert csv.status_code == 200 and csv.text.count("\n") == 25  # header + 24 rows
    assert (await client.get(f"/api/v1/runs/{run['run_id']}/files/..%2F..%2Fsecret")).status_code == 404


async def test_errors_are_clear(client):
    assert (await client.get("/api/v1/schemas/nope")).status_code == 404
    assert (await client.get("/api/v1/runs/nope")).status_code == 404
    bad_field = await client.post(
        "/api/v1/runs", json={"domain": "vehicle", "overrides": {"nope": {"mode": "inc"}}}
    )
    assert bad_field.status_code == 422 and "unknown field 'nope'" in bad_field.json()["detail"]
    bad_spec = await client.post(
        "/api/v1/runs", json={"domain": "vehicle", "overrides": {"rpm": {"$gen": "float", "mode": "sine"}}}
    )
    assert bad_spec.status_code == 422
    too_big = await client.post("/api/v1/preview", json={"domain": "vehicle", "devices": 100, "limit": 100})
    assert too_big.status_code == 422 and "capped" in too_big.json()["detail"]
    assert (await client.post("/api/v1/runs", json={"domain": "vehicle", "limit": 0})).status_code == 422


async def test_scenario_endpoint_reports_its_verdict(client):
    response = await client.post(
        "/api/v1/scenarios/construction_theft_geofence/run",
        params={"wait": "true"},
        json={"period": 0, "sinks": ["memory"]},
    )
    assert response.status_code == 200
    assert response.json()["scenario_check"]["passed"] is True


async def test_register_custom_schema(client):
    raw = json.loads((ROOT / "examples" / "custom_schema" / "greenhouse.json").read_text(encoding="utf-8"))
    assert (await client.post("/api/v1/schemas/validate", json=raw)).json()["valid"] is True
    assert (await client.post("/api/v1/schemas", json=raw)).status_code == 201
    assert (await client.post("/api/v1/schemas", json=raw)).status_code == 409
    sample = (await client.get("/api/v1/schemas/greenhouse/sample", params={"count": 2})).json()
    assert sample["payloads"][0]["deviceId"] == "GH-001"
    broken = {**raw, "payload": {"x": {"$gen": "float", "mode": "random"}}}
    assert (await client.post("/api/v1/schemas/validate", json=broken)).status_code == 422
