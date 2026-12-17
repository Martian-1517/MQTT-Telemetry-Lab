"""Generate the Postman collection and environments in ``postman/``.

    python scripts/build_postman_collection.py

The collection is generated (instead of hand-edited) so request bodies are always valid JSON
and stay in sync with the API. Import the output files into Postman: File -> Import.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "postman"
CUSTOM_SCHEMA = json.loads(
    (ROOT / "examples" / "custom_schema" / "greenhouse.json").read_text(encoding="utf-8")
)

STATUS_OK = 'pm.test("HTTP 200", () => pm.response.to.have.status(200));'
SAVE_RUN = """pm.test("run accepted", () => pm.expect(pm.response.code).to.be.oneOf([200, 202]));
const run = pm.response.json();
pm.collectionVariables.set("runId", run.run_id);
console.log(`runId = ${run.run_id} (${run.status}) - stream: ${run.links.stream}`);"""
SCENARIO_PASSED = (
    SAVE_RUN
    + """
pm.test("scenario expectations met", () => pm.expect(run.scenario_check && run.scenario_check.passed).to.eql(true));"""
)


def request(
    name: str,
    method: str,
    path: str,
    *,
    body: Any = None,
    query: list[tuple[str, Any]] | None = None,
    tests: str | None = None,
    prerequest: str | None = None,
    description: str = "",
    base: str = "{{baseUrl}}",
) -> dict[str, Any]:
    raw = base + path
    if query:
        raw += "?" + "&".join(f"{key}={value}" for key, value in query)
    url: dict[str, Any] = {
        "raw": raw,
        "host": [base],
        "path": [part for part in path.strip("/").split("/") if part],
    }
    if query:
        url["query"] = [
            {"key": key, "value": str(value).lower() if isinstance(value, bool) else str(value)}
            for key, value in query
        ]
    item: dict[str, Any] = {
        "name": name,
        "request": {"method": method, "header": [], "url": url, "description": description},
    }
    if body is not None:
        item["request"]["header"].append({"key": "Content-Type", "value": "application/json"})
        raw_body = body if isinstance(body, str) else json.dumps(body, indent=2)
        item["request"]["body"] = {"mode": "raw", "raw": raw_body, "options": {"raw": {"language": "json"}}}
    events = []
    if prerequest:
        events.append(
            {"listen": "prerequest", "script": {"type": "text/javascript", "exec": prerequest.splitlines()}}
        )
    if tests:
        events.append({"listen": "test", "script": {"type": "text/javascript", "exec": tests.splitlines()}})
    if events:
        item["event"] = events
    return item


def folder(name: str, description: str, items: list[dict[str, Any]]) -> dict[str, Any]:
    return {"name": name, "description": description, "item": items}


def build_collection() -> dict[str, Any]:
    system = folder(
        "0. System",
        "Is the simulator up, and what can it do?",
        [
            request(
                "Health",
                "GET",
                "/health",
                tests=STATUS_OK
                + '\npm.test("status ok", () => pm.expect(pm.response.json().status).to.eql("ok"));',
            ),
            request("Capabilities & limits", "GET", "/api/v1/info", tests=STATUS_OK),
        ],
    )
    explore = folder(
        "1. Explore schemas",
        "Standards-based schemas: vehicle (COVESA VSS), flight (OpenSky), bank (Open Banking UK), school (Ed-Fi), "
        "construction (ISO 15143-3), healthcare (FHIR), energy (OBIS), cold_chain (GS1 EPCIS). Change the `domain` variable.",
        [
            request("List schemas", "GET", "/api/v1/schemas", tests=STATUS_OK),
            request("Get schema", "GET", "/api/v1/schemas/{{domain}}", tests=STATUS_OK),
            request(
                "Fields & aliases (override targets)",
                "GET",
                "/api/v1/schemas/{{domain}}/fields",
                tests=STATUS_OK,
                description="Every generated field with its alias, generator and mode - use these names in `overrides` and `timeline`.",
            ),
            request(
                "Sample payloads",
                "GET",
                "/api/v1/schemas/{{domain}}/sample",
                query=[("count", 3), ("seed", 42)],
                tests=STATUS_OK,
            ),
            request(
                "JSON Schema contract",
                "GET",
                "/api/v1/schemas/{{domain}}/contract",
                tests=STATUS_OK,
                description="Draft 2020-12 JSON Schema of the payloads - give it to the team building the consumer.",
            ),
        ],
    )
    generate = folder(
        "2. Generate data",
        "`limit` = payloads per device, `period` = seconds between payloads (0 = burst), `devices` = parallel "
        "asyncio device tasks. Field behaviours: inc / dec / stale / walk / random / sine.",
        [
            request(
                "Preview (instant, nothing saved)",
                "POST",
                "/api/v1/preview",
                body={"domain": "{{domain}}", "limit": 3, "devices": 2, "seed": 7},
                tests=STATUS_OK,
            ),
            request(
                "Start run - console, 10 payloads at 1/s",
                "POST",
                "/api/v1/runs",
                body={"domain": "{{domain}}", "limit": 10, "period": 1, "sinks": ["console"]},
                tests=SAVE_RUN,
                description="Payloads print in the simulator's terminal (or `docker compose logs -f simulator`).",
            ),
            request(
                "Start run - inc / dec / stale overrides + CSV",
                "POST",
                "/api/v1/runs",
                body={
                    "domain": "school",
                    "devices": 3,
                    "limit": 60,
                    "period": 0.2,
                    "seed": 7,
                    "sinks": ["console", "csv"],
                    "overrides": {
                        "co2": {"mode": "inc", "step": 25},
                        "temperature": {"mode": "stale", "start": 21.5},
                        "pm25": {"mode": "dec", "step": 0.2, "min": 0},
                    },
                },
                tests=SAVE_RUN,
            ),
            request(
                "Start run - fault on one device (timeline) + chaos",
                "POST",
                "/api/v1/runs",
                body={
                    "domain": "vehicle",
                    "devices": 5,
                    "limit": 40,
                    "period": 0.25,
                    "seed": 1517,
                    "sinks": ["console", "jsonl"],
                    "timeline": [
                        {
                            "at": 10,
                            "field": "coolant_temp",
                            "devices": [0],
                            "set": {"mode": "inc", "step": 2.5},
                            "note": "thermostat stuck",
                        }
                    ],
                    "chaos": {"duplicate_rate": 0.05, "drop_rate": 0.02, "null_rate": 0.01},
                },
                tests=SAVE_RUN,
            ),
            request(
                "Start run - publish to MQTT",
                "POST",
                "/api/v1/runs",
                body={
                    "domain": "{{domain}}",
                    "devices": 3,
                    "limit": 20,
                    "period": 0.5,
                    "sinks": ["console", {"type": "mqtt", "qos": 1}],
                },
                tests=SAVE_RUN,
                description="Needs a broker: `docker compose --profile mqtt up`. Topic: dt/telemetry-lab/<domain>/<device_id>/... "
                "Watch with: docker compose exec mosquitto mosquitto_sub -t 'dt/#' -v",
            ),
            request(
                "Start run - bulk burst to CSV (wait)",
                "POST",
                "/api/v1/runs",
                query=[("wait", True)],
                body={
                    "domain": "energy",
                    "devices": 50,
                    "limit": 500,
                    "period": 0,
                    "seed": 1,
                    "sinks": ["csv"],
                },
                tests=SAVE_RUN,
                description="25,000 payloads with simulated 15-minute timestamps (~5 days per meter) generated as fast as possible.",
            ),
        ],
    )
    monitor = folder(
        "3. Monitor a run",
        "Uses the `runId` collection variable saved by the last 'Start run' request.",
        [
            request("List runs", "GET", "/api/v1/runs", tests=STATUS_OK),
            request(
                "Run status & stats (wait until finished)",
                "GET",
                "/api/v1/runs/{{runId}}",
                query=[("wait", True), ("timeout", 60)],
                tests=STATUS_OK,
                description="Drop `wait=true` to poll the live progress instead.",
            ),
            request(
                "Recent payloads",
                "GET",
                "/api/v1/runs/{{runId}}/payloads",
                query=[("limit", 5)],
                tests=STATUS_OK,
            ),
            request(
                "Expected alerts (the oracle)",
                "GET",
                "/api/v1/runs/{{runId}}/alerts",
                tests=STATUS_OK,
                description="The alerts a correct application must raise for this run.",
            ),
            request("Files", "GET", "/api/v1/runs/{{runId}}/files", tests=STATUS_OK),
            request(
                "Download manifest.json", "GET", "/api/v1/runs/{{runId}}/files/manifest.json", tests=STATUS_OK
            ),
            request(
                "Download payloads.csv",
                "GET",
                "/api/v1/runs/{{runId}}/files/payloads.csv",
                tests=STATUS_OK,
                description="Only exists when the run used the csv sink (the bulk burst run does). Use 'Send and Download' in Postman.",
            ),
            request("Stop run", "POST", "/api/v1/runs/{{runId}}/stop", tests=STATUS_OK),
        ],
    )
    verify = folder(
        "4. Verify alerts",
        "POST the alerts your application raised; get precision / recall / F1 and PASS/FAIL.",
        [
            request(
                "Verify - echo the oracle (sanity check, PASS)",
                "POST",
                "/api/v1/runs/{{runId}}/verify",
                prerequest="""pm.sendRequest(pm.variables.replaceIn("{{baseUrl}}/api/v1/runs/{{runId}}/alerts"), (err, res) => {
  if (err) { console.error(err); return; }
  const reported = res.json().alerts.map(a => ({ rule_id: a.rule_id, device_id: a.device_id, seq: a.seq }));
  pm.collectionVariables.set("reportedAlerts", JSON.stringify(reported));
});""",
                body='{\n  "reported": {{reportedAlerts}},\n  "seq_tolerance": 0\n}',
                tests=STATUS_OK
                + '\npm.test("verdict PASS", () => pm.expect(pm.response.json().verdict).to.eql("PASS"));',
            ),
            request(
                "Verify - example report from your app",
                "POST",
                "/api/v1/runs/{{runId}}/verify",
                body={
                    "reported": [
                        {"rule_id": "OVERHEAT", "device_id": "REPLACE-WITH-DEVICE-ID", "seq": 19},
                    ],
                    "seq_tolerance": 1,
                    "rule_aliases": {"OVERHEAT": "ENGINE_OVERHEAT"},
                    "min_severity": "warning",
                },
                tests=STATUS_OK,
                description="`rule_aliases` maps your rule names to simulator ids; `seq_tolerance` accepts slightly late alerts.",
            ),
        ],
    )
    scenarios = folder(
        "5. Scenarios",
        "Ready-made, reproducible test cases with expected alerts. `?wait=true` returns the scenario_check verdict.",
        [
            request("List scenarios", "GET", "/api/v1/scenarios", tests=STATUS_OK),
            request("Get scenario", "GET", "/api/v1/scenarios/vehicle_engine_overheat", tests=STATUS_OK),
            *[
                request(
                    f"Run - {name}",
                    "POST",
                    f"/api/v1/scenarios/{name}/run",
                    query=[("wait", True)],
                    body={"period": 0},
                    tests=SCENARIO_PASSED,
                )
                for name in (
                    "vehicle_engine_overheat",
                    "flight_emergency_descent",
                    "bank_fraud_burst",
                    "school_co2_buildup",
                    "construction_theft_geofence",
                    "healthcare_patient_deterioration",
                    "energy_grid_overvoltage",
                    "cold_chain_reefer_failure",
                    "vehicle_chaos_resilience",
                )
            ],
        ],
    )
    demo = folder(
        "6. Demo - test an application end-to-end",
        "Start the demo consumer first: `uvicorn examples.alert_consumer.app:app --port 9000` "
        "(or `docker compose --profile demo up`). Run the 4 requests in order.",
        [
            request("1. Reset the consumer", "DELETE", "/alerts", base="{{consumerUrl}}", tests=STATUS_OK),
            request(
                "2. Run the overheat scenario -> webhook to the consumer",
                "POST",
                "/api/v1/scenarios/vehicle_engine_overheat/run",
                query=[("wait", True)],
                body={
                    "period": 0.02,
                    "sinks": ["console", {"type": "webhook", "url": "{{consumerIngestUrl}}"}],
                    "chaos": {"duplicate_rate": 0.05},
                },
                tests=SAVE_RUN,
            ),
            request(
                "3. Alerts raised by the consumer",
                "GET",
                "/alerts",
                base="{{consumerUrl}}",
                tests=STATUS_OK
                + '\npm.collectionVariables.set("consumerReport", JSON.stringify(pm.response.json()));',
            ),
            request(
                "4. Verify the consumer against the oracle",
                "POST",
                "/api/v1/runs/{{runId}}/verify",
                body="{{consumerReport}}",
                tests=STATUS_OK
                + '\npm.test("consumer raised the right alerts", () => pm.expect(pm.response.json().verdict).to.eql("PASS"));',
            ),
        ],
    )
    opendata = folder(
        "7. Live open data (OpenSky)",
        "Seed flight simulations with real aircraft currently in the air (anonymous: 400 credits/day; 1 credit per request).",
        [
            request(
                "Fetch live aircraft",
                "POST",
                "/api/v1/opendata/opensky/fetch",
                body={"bbox": [49.5, -2.5, 53.5, 3.5], "limit": 10},
                tests=STATUS_OK,
            ),
            request("List profile files", "GET", "/api/v1/opendata/profiles", tests=STATUS_OK),
            request(
                "Simulate the live aircraft",
                "POST",
                "/api/v1/runs",
                body={
                    "domain": "flight",
                    "devices": 10,
                    "limit": 30,
                    "period": 0.5,
                    "profiles_file": "flight_opensky_latest.json",
                    "sinks": ["console", "csv"],
                },
                tests=SAVE_RUN,
            ),
        ],
    )
    custom = folder(
        "8. Bring your own schema",
        "Any industry can add a domain: validate it, register it, then use it like the built-ins.",
        [
            request(
                "Validate a custom schema",
                "POST",
                "/api/v1/schemas/validate",
                body=CUSTOM_SCHEMA,
                tests=STATUS_OK,
            ),
            request(
                "Register it (in memory)",
                "POST",
                "/api/v1/schemas",
                query=[("overwrite", True)],
                body=CUSTOM_SCHEMA,
                tests='pm.test("HTTP 201", () => pm.response.to.have.status(201));',
                description="Add `persist=true` to also save it to schemas/custom/greenhouse.json.",
            ),
            request(
                "Sample it", "GET", "/api/v1/schemas/greenhouse/sample", query=[("count", 3)], tests=STATUS_OK
            ),
        ],
    )
    return {
        "info": {
            "_postman_id": str(uuid.uuid5(uuid.NAMESPACE_URL, "mqtt-telemetry-lab/postman")),
            "name": "MQTT Telemetry Lab - Telemetry Simulator",
            "description": "Generate standards-based IoT mock data with asyncio, inject faults, and verify that your "
            "application raises the right alerts. Start the simulator (`telemetry-sim serve` or `docker compose up`), "
            "select the 'MQTT Telemetry Lab - local' environment, then run the folders in order.",
            "schema": "https://schema.getpostman.com/json/collection/v2.1.0/collection.json",
        },
        "item": [system, explore, generate, monitor, verify, scenarios, demo, opendata, custom],
        "variable": [
            {"key": "baseUrl", "value": "http://localhost:8000"},
            {"key": "domain", "value": "vehicle"},
            {"key": "runId", "value": ""},
            {"key": "consumerUrl", "value": "http://localhost:9000"},
            {"key": "consumerIngestUrl", "value": "http://localhost:9000/ingest"},
            {"key": "reportedAlerts", "value": "[]"},
            {"key": "consumerReport", "value": '{"reported": []}'},
        ],
    }


def environment(name: str, values: dict[str, str]) -> dict[str, Any]:
    return {
        "id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"mqtt-telemetry-lab/env/{name}")),
        "name": name,
        "values": [
            {"key": key, "value": value, "type": "default", "enabled": True} for key, value in values.items()
        ],
        "_postman_variable_scope": "environment",
    }


def main() -> None:
    OUT.mkdir(exist_ok=True)
    files = {
        "MQTT-Telemetry-Lab.postman_collection.json": build_collection(),
        "local.postman_environment.json": environment(
            "MQTT Telemetry Lab - local",
            {
                "baseUrl": "http://localhost:8000",
                "consumerUrl": "http://localhost:9000",
                "consumerIngestUrl": "http://localhost:9000/ingest",
            },
        ),
        "docker.postman_environment.json": environment(
            "MQTT Telemetry Lab - docker compose",
            {
                "baseUrl": "http://localhost:8000",
                "consumerUrl": "http://localhost:9000",
                # the simulator container reaches the consumer by its compose service name
                "consumerIngestUrl": "http://alert-consumer:9000/ingest",
            },
        ),
    }
    for name, document in files.items():
        (OUT / name).write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
        print(f"wrote postman/{name}")


if __name__ == "__main__":
    main()
