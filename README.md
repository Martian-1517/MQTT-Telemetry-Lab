# MQTT Telemetry Lab — IoT telemetry simulator with an alert oracle

[![CI](https://github.com/Martian-1517/MQTT-Telemetry-Lab/actions/workflows/ci.yml/badge.svg)](https://github.com/Martian-1517/MQTT-Telemetry-Lab/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.11%20%7C%203.12%20%7C%203.13-blue)
![FastAPI](https://img.shields.io/badge/API-FastAPI-009688)
![Docker](https://img.shields.io/badge/deploy-docker%20compose-2496ED)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

> **How do you verify that an IoT application raises the right alert before you have access to physical devices?**

Generating bulk JSON is easy. Knowing what your application *should* do with it is the hard part. This
simulator does both:

1. It generates realistic telemetry for **8 industries**, using payload shapes taken from **open standards**
   (Open Banking UK, OpenSky/ADS-B, COVESA VSS, Ed-Fi, ISO 15143-3, HL7 FHIR, IEC 62056 OBIS, GS1 EPCIS).
2. Each field follows a behaviour you configure: `inc`, `dec`, `stale`, `walk`, `random`, `sine`, or a
   derived expression. You can inject faults on a **timeline** (for example, "device 3's coolant starts
   climbing at payload 10") and add **network chaos** (drops, duplicates, out-of-order messages, nulls, spikes).
3. It works out the **exact alerts a correct application must raise**. This is the *oracle*.
4. You send the alerts your application actually raised to `/verify`. You get back precision, recall,
   detection delay and a **PASS/FAIL** verdict.

Everything runs locally from **Postman**, the **CLI** or **Docker**. Payloads can go to the terminal, CSV,
JSONL, a webhook (your app) or MQTT (local Mosquitto, or AWS IoT Core).

---

## Contents

- [Highlights](#highlights)
- [Architecture](#architecture)
- [Quick start](#quick-start)
- [Your first run from Postman](#your-first-run-from-postman)
- [Run configuration](#run-configuration)
- [Field behaviours: inc / dec / stale and friends](#field-behaviours-inc--dec--stale-and-friends)
- [Domain schemas (open standards)](#domain-schemas-open-standards)
- [Alert rules: the oracle](#alert-rules-the-oracle)
- [Verifying your application](#verifying-your-application)
- [Scenarios](#scenarios)
- [Chaos injection](#chaos-injection)
- [Sinks: where the data goes](#sinks-where-the-data-goes)
- [Live open data: OpenSky Network](#live-open-data-opensky-network)
- [Bring your own schema](#bring-your-own-schema)
- [CLI reference](#cli-reference)
- [REST API reference](#rest-api-reference)
- [Project structure](#project-structure)
- [Testing & CI](#testing--ci)
- [Corporate networks (TLS inspection)](#corporate-networks-tls-inspection)
- [Roadmap](#roadmap)
- [Standards & attribution](#standards--attribution)
- [License](#license)

## Highlights

| | |
|---|---|
| **Standards-based mock data** | 8 domain schemas whose field names come from the published specs (sources listed in each schema file) |
| **asyncio engine** | one task per device, `limit` payloads per device, drift-free `period` pacing, jitter, ramp-up, burst mode with simulated "time-warp" timestamps |
| **Field behaviours** | `inc` · `dec` · `stale` · `walk` (with mean reversion) · `random` · `sine` · safe derived expressions (`prev.odometer + speed * dt / 3600`) |
| **Fault timeline** | change any field's behaviour at payload *N*, for selected devices only |
| **Chaos** | packet loss, QoS-1 style duplicates, out-of-order delivery, null readings, single-sample spikes |
| **Alert oracle** | thresholds, ranges, sets, deltas, geofences, compound `all`/`any`, edge/level triggers, debounce, per-device thresholds |
| **Verification** | `POST /runs/{id}/verify`: matched / missed / unexpected, precision, recall, F1, detection delay, PASS/FAIL |
| **Sinks** | rich console · CSV · JSONL · webhook (ordered per device, retries) · MQTT (Mosquitto or AWS IoT Core with X.509) |
| **Interfaces** | REST API + OpenAPI docs, WebSocket live stream, browser dashboard, CLI, Postman collection (checked with Newman in CI) |
| **Live open data** | seed flights from aircraft that are in the air right now (OpenSky Network) |
| **Contracts** | a JSON Schema (draft 2020-12) for every domain's payloads, generated automatically |
| **Reproducible** | same `seed` and config give the same data; every run saves a `manifest.json` you can replay |

## Architecture

```mermaid
flowchart LR
  subgraph inputs[Inputs]
    S["schemas/*.json<br/>standards-based templates"]
    SC["scenarios/*.json<br/>fault timelines + expectations"]
    OS[("OpenSky Network<br/>live aircraft")]
  end
  PM["Postman / curl / CI"] -->|REST| API["FastAPI"]
  CLI["telemetry-sim CLI"] --> RM
  API --> RM["RunManager<br/>limits, lifecycle"]
  S --> CMP["Compiler<br/>validate, overrides, probe build"]
  SC --> RM
  OS -->|device profiles| CMP
  CMP --> ENG["asyncio engine<br/>one task per device"]
  RM --> ENG
  ENG --> CH["chaos<br/>drop, dup, reorder, null, spike"]
  CH --> OR["alert oracle<br/>expected alerts"]
  CH --> Q[["bounded queue<br/>back-pressure"]]
  Q --> DSP["dispatcher"]
  DSP --> K1["console"]
  DSP --> K2["CSV / JSONL"]
  DSP --> K3["webhook -> your app"]
  DSP --> K4["MQTT -> Mosquitto / AWS IoT Core"]
  DSP --> WS["WebSocket + dashboard"]
  APP["your application"] -->|alerts it raised| V["/verify<br/>precision, recall, PASS/FAIL"]
  OR --> V
```

Some design decisions:

- **Rules are evaluated on the payload as delivered** (after chaos), because that is all your application
  can see. A dropped payload produces no expected alert. A null reading counts as *unknown*: it neither
  raises an alert nor resets one.
- **Chaos has its own random number stream.** Turning chaos on changes only how the data is delivered;
  the generated values stay the same, so you can compare a clean run with a noisy one directly.
- **Pacing uses a monotonic clock** (`t0 + seq * period`), so long runs don't drift. Timestamps come from a
  **simulated clock** by default. In burst mode (`period: 0`) every schema advances by its natural
  interval: 1 s for vehicles, 15 min for smart meters, 10 min for construction machines.
- **Expressions run on an AST whitelist, never `eval`.** Schemas and overrides arrive over HTTP, so
  they must not be able to execute code.

## Quick start

### Option A: Python (3.11+)

```powershell
git clone https://github.com/Martian-1517/MQTT-Telemetry-Lab.git
cd MQTT-Telemetry-Lab
python -m venv .venv
.\.venv\Scripts\Activate.ps1          # macOS / Linux: source .venv/bin/activate
pip install -e ".[dev,mqtt]"

telemetry-sim serve                     # API -> http://localhost:8000/docs   dashboard -> /dashboard
```

You don't need the server to try it:

```powershell
telemetry-sim schemas                   # list the 8 domains
telemetry-sim sample bank -n 2          # instant Open Banking transactions
telemetry-sim run vehicle --devices 3 --limit 20 --period 0.5 --set coolant_temp.mode=inc --set coolant_temp.step=2 --sink console --sink csv
telemetry-sim scenario --all            # self-test: every scenario must PASS
```

### Option B: Docker

```bash
docker compose up --build                                   # simulator only -> http://localhost:8000
docker compose --profile mqtt --profile demo up --build     # + Mosquitto (:1883) + demo app under test (:9000)
docker compose logs -f simulator                            # the console sink prints here
```

Generated files appear in `./output/<run_id>/` on your machine. The `schemas/` and `scenarios/` folders
are mounted into the container, so you can edit them without rebuilding.

### Option C: Postman

Import `postman/MQTT-Telemetry-Lab.postman_collection.json` together with `postman/local.postman_environment.json`
(or `docker.postman_environment.json`). Run the folders in order. Requests that start a run save
`runId` automatically, so the *Monitor* and *Verify* folders work straight away.

## Your first run from Postman

`POST http://localhost:8000/api/v1/runs`

```json
{
  "domain": "school",
  "devices": 3,
  "limit": 60,
  "period": 0.5,
  "seed": 7,
  "sinks": ["console", "csv"],
  "overrides": {
    "co2":         { "mode": "inc",   "step": 25 },
    "temperature": { "mode": "stale", "start": 21.5 },
    "pm25":        { "mode": "dec",   "step": 0.2, "min": 0 }
  }
}
```

- `limit` is the number of payloads **per device** (total = `devices × limit`). `period` is the delay
  between payloads in seconds (`0` = as fast as possible).
- `overrides` changes a field's behaviour. Refer to the field by its **alias** (`co2`) or its full payload
  path (`environment.co2Ppm`). `GET /api/v1/schemas/school/fields` lists every field you can override.
- The terminal running the simulator shows one summary line per payload, with alerts in red:

```text
14:49:00 GBHS-SCI-101 #23    co2=1031  temperature=21.5  pm25=4.4 ...
 ALERT  WARNING  CO2_ELEVATED  device=GBHS-SCI-101 seq=23  CO2 1031 ppm >= 1000 ppm
```

The response (`202 Accepted`) includes a `run_id` and links: `alerts`, `verify`, `files`, `stop`, and a
`ws://…/stream` WebSocket. Add `?wait=true` to block until the run finishes; this is handy in CI.

## Run configuration

| Field | Default | Meaning |
|---|---|---|
| `domain` | required | Schema to simulate (`vehicle`, `flight`, `bank`, `school`, `construction`, `healthcare`, `energy`, `cold_chain`, or your own) |
| `limit` | `10` | Payloads **per device** |
| `period` | `1.0` | Seconds between payloads per device; `0` = burst |
| `devices` | `1` | Concurrent simulated devices (one asyncio task each) |
| `jitter` | `0` | Random ± fraction of `period` (network-like timing) |
| `ramp_up` | `0` | Seconds over which device start times are spread out |
| `seed` | random | Reproducibility; the seed used is always stored in the manifest |
| `clock` | `simulated` | `simulated`: timestamps = `start_time + n × tick`; `realtime`: wall clock |
| `start_time` / `tick` | now / `period` or schema default | Simulated clock start and seconds per payload (time-warp) |
| `sinks` | `["console"]` | `console`, `csv`, `jsonl`, `webhook`, `mqtt`, `memory` (strings or full objects) |
| `overrides` | `{}` | `field -> partial generator spec`, a full `{"$gen": …}` spec, or a literal value |
| `timeline` | `[]` | `{"at": N, "field": …, "set": …, "devices": [i, …]}`: change behaviour at payload N |
| `chaos` | off | See [Chaos injection](#chaos-injection) |
| `alert_overrides` / `extra_alerts` | — | Change a schema rule's thresholds (`{"ENGINE_OVERHEAT": {"value": 105}}`) or add rules |
| `profiles` / `profiles_file` | schema's | Per-device static attributes (for example, live OpenSky aircraft) |
| `save_artifacts` | `true` | Write `manifest.json` and `expected_alerts.jsonl` |

Safety limits (environment variables): `SIM_MAX_DEVICES` (10,000), `SIM_MAX_PAYLOADS_PER_RUN` (1,000,000), `SIM_MAX_ACTIVE_RUNS` (10).

## Field behaviours: inc / dec / stale and friends

Every generated field in a schema is a small JSON spec with `"$gen"`:

```json
"co2Ppm": { "$gen": "int", "mode": "inc", "as": "co2", "start": [480, 620], "step": [4, 14],
            "min": 400, "max": 1800, "on_limit": "reset", "unit": "ppm" }
```

| `mode` (for `int` / `float`) | Each payload… | Typical use |
|---|---|---|
| `inc` | previous **+** `step` | CO₂ building up, counters, a failing thermostat |
| `dec` | previous **−** `step` | fuel, battery, DEF draining |
| `stale` | stays at `start` | a stuck or unchanged sensor, constants |
| `walk` | previous ± random `step`, with optional `revert` towards `start` | realistic noisy sensors |
| `random` | uniform in `[min, max]` | independent samples |
| `sine` | `start + amplitude·sin(2πn/cycle)` (or `period_s` of simulated time) | daily load curves |

- `start` and `step` accept a number, a `[low, high]` range (drawn per device or per payload), or `"$profile.key"`.
- `on_limit` sets what happens at `min`/`max`: `clamp` (saturate), `wrap` (counter rollover), `bounce` (reverse), `reset` (refill or refuel).
- Formatting options: `noise` (added to the output only), `precision`, and `as_string` (for example, Open Banking amounts as `"12.50"`).

Other generators: `choice` (`random` / `cycle` / `stale`, with `weights`), `bool` (`random` / `stale` / `toggle`),
`uuid`, `hex`, `sequence`, `timestamp` (`iso`, `iso_ms`, `epoch`, `epoch_ms`, `date`, `time`, `offset_s`),
`template` (`"REF{seq:08d}"`), `faker` (`company`, `iban`, `vin`…, seeded), `profile`, `const`, and **`expr`**:

```json
"TraveledDistance": { "$gen": "expr", "as": "odometer", "start": "$profile.odometer_km",
                      "expr": "prev.odometer + speed * dt / 3600" }
```

Expressions can use aliases computed earlier in the same payload, `prev.<alias>`, `seq n dt t device_index profile`,
math functions (`clamp`, `sin`, `radians`, …) and seeded randomness (`uniform`, `gauss`, `chance`, `randint`, `pick`).
Top-level `variables` are computed first and are not emitted. The bank schema uses one to keep a running
balance that always reconciles with the transactions.

## Domain schemas (open standards)

| Domain | Standard the payload follows | What's simulated | Built-in alerts |
|---|---|---|---|
| `vehicle` | **COVESA VSS** signal tree (as used by AWS IoT FleetWise) + OBD-II DTCs | speed → odometer, GPS, RPM; fuel `dec`; coolant, oil, 12 V | `ENGINE_OVERHEAT` `LOW_OIL_PRESSURE` `LOW_FUEL` `OVERSPEED` `LOW_BATTERY_VOLTAGE` `DTC_PRESENT` |
| `flight` | **OpenSky Network** state vectors (ADS-B) + ICAO squawk codes | position from velocity and track; vertical rate from altitude | `SQUAWK_EMERGENCY` `SQUAWK_RADIO_FAILURE` `SQUAWK_HIJACK` `RAPID_DESCENT` `LOW_ALTITUDE` |
| `bank` | **Open Banking UK v3.1** `OBTransaction6`, ISO 18245 MCC, ISO 4217 | debits/credits, merchants, running balance | `HIGH_VALUE_TRANSACTION` `HIGH_RISK_MERCHANT` `ACCOUNT_OVERDRAWN` `FOREIGN_CURRENCY` |
| `school` | **Ed-Fi** identifiers and attendance descriptors + BB101 / WHO air-quality limits | CO₂ `inc` during a lesson, PM2.5, comfort, attendance | `CO2_ELEVATED` `CO2_CRITICAL` `PM25_UNHEALTHY` `TEMPERATURE_OUT_OF_RANGE` `OVER_CAPACITY` |
| `construction` | **ISO/TS 15143-3 (AEMP 2.0)** + SAE J1939 SPNs | operating/idle hours, fuel used → fuel %, DEF `dec`, loads, site geofence | `LOW_FUEL` `LOW_DEF` `ENGINE_OVERHEAT` `LOW_OIL_PRESSURE` `GEOFENCE_EXIT` `ACTIVE_FAULT` |
| `healthcare` | **HL7 FHIR R4 Observation** (vital-signs profile, LOINC + UCUM), NEWS2 thresholds | HR, RR, SpO₂, temperature, blood pressure (synthetic patients) | `TACHYCARDIA` `BRADYCARDIA` `HYPOXAEMIA` `TACHYPNOEA` `BRADYPNOEA` `HYPOTENSION` `HYPERTHERMIA` `HYPOTHERMIA` |
| `energy` | **IEC 62056 OBIS** codes, EN 50160 / ANSI C84.1 limits | daily sine load, kWh registers integrated from kW, solar export, V/A/Hz/PF | `OVERVOLTAGE` `UNDERVOLTAGE` `FREQUENCY_DEVIATION` `LOW_POWER_FACTOR` `HIGH_DEMAND` `METER_TAMPER` |
| `cold_chain` | **GS1 EPCIS 2.0** sensor events (JSON-LD) | temperature per product band, humidity, light (door), shock, logger battery | `TEMPERATURE_EXCURSION_HIGH/LOW` `DOOR_OPENED` `SHOCK_DETECTED` `LOGGER_LOW_BATTERY` |

Each schema lists its sources in `standards` (`GET /api/v1/schemas/{domain}`). In normal operation the
vehicle, flight, healthcare, energy and cold-chain baselines produce no alerts at all (a test enforces this).
So an alert during a scenario run is caused by that scenario, not by random noise.

## Alert rules: the oracle

```json
{ "id": "ENGINE_OVERHEAT", "severity": "critical", "field": "coolant_temp", "op": ">=", "value": 110,
  "consecutive": 2, "trigger": "edge", "message": "Coolant {value} C >= {threshold} C" }
```

- **Operators:** `> >= < <= == != in not_in between outside contains not_contains empty not_empty outside_geofence inside_geofence`.
- **`trigger`:** `edge` (default) raises once when the condition becomes true, and again only after it
  clears. `level` raises on every payload while the condition holds (use it for transactions).
- **`consecutive`:** a debounce. The condition must hold for N payloads in a row, so a single spike does not raise an alert.
- **Compound rules:** `all` / `any` lists of conditions.
- **Change rules:** `"of": "delta"` / `"abs_delta"` compare the change since the previous payload instead of the value.
- **Field comparisons:** `value_field` compares two payload fields (for example, headcount > seats).
- **Per-device thresholds:** `"value": "$profile.temp_max"`. Each pallet or meter carries its own limits.
- **Geofence:** `"op": "outside_geofence", "lon_field": "lon", "center": ["$profile.site_lat", "$profile.site_lon"], "radius_m": 500`.

## Verifying your application

```mermaid
sequenceDiagram
  participant P as Postman / CI
  participant S as Simulator
  participant A as Your application
  P->>S: POST /api/v1/scenarios/vehicle_engine_overheat/run (webhook sink -> A)
  S->>A: POST /ingest  x 200 payloads (ordered per device, chaos optional)
  A->>A: your alert logic
  P->>A: GET /alerts
  P->>S: POST /api/v1/runs/{run_id}/verify  { "reported": [...] }
  S-->>P: PASS / FAIL, precision, recall, missed & unexpected alerts
```

```json
POST /api/v1/runs/{run_id}/verify
{
  "reported": [ { "rule_id": "OVERHEAT", "device_id": "KPUT855E6D00P2548", "seq": 19 } ],
  "rule_aliases": { "OVERHEAT": "ENGINE_OVERHEAT" },
  "seq_tolerance": 1,
  "min_severity": "warning"
}
```

Each reported alert is matched on `(rule_id, device_id)` plus the payload's `message_id` (preferred) or
its `seq`. Every webhook request carries `X-Simulator-Seq` and `X-Simulator-Device-Id` headers, so your app
can report these exactly. The response contains `verdict`, `precision`, `recall`, `f1`,
`detection_delay_payloads`, a per-rule breakdown, and lists of **missed** and **unexpected** alerts.

**Try it end to end** with the bundled *application under test* in
[`examples/alert_consumer/app.py`](examples/alert_consumer/app.py) (Postman folder 6, or
`docker compose --profile demo up`). Then make it buggy, for example `CONSUMER_OVERHEAT_THRESHOLD=115`, and
watch the verifier catch it:

```text
VERDICT: FAIL  matched=1 missed=1 unexpected=1 precision=0.5 recall=0.5
missed: ENGINE_OVERHEAT@19 (Coolant 113.1 C >= 110 C)      <- the oracle explains what was expected
```

## Scenarios

Reproducible test cases in `scenarios/*.json`. Each one combines a run config, a fault timeline and the
alerts it must produce. `exclusive: true` means no other alert may fire.

| Scenario | Story | Expected |
|---|---|---|
| `vehicle_engine_overheat` | 1 of 5 vehicles: thermostat stuck, coolant `inc` 2.5 °C/payload | `ENGINE_OVERHEAT` ×1, `DTC_PRESENT` ×1 |
| `vehicle_chaos_resilience` | 10 healthy vehicles over a lossy, duplicating, reordering network | **zero** alerts (false-positive test) |
| `flight_emergency_descent` | squawk 7700 + −40 m/s descent to 3,000 m | `SQUAWK_EMERGENCY`, `RAPID_DESCENT` — and *not* `LOW_ALTITUDE` |
| `bank_fraud_burst` | compromised account: escalating crypto cash-out | 7× `HIGH_VALUE_TRANSACTION`, ≥11× `HIGH_RISK_MERCHANT`, overdraft |
| `school_co2_buildup` | 70-minute lesson, windows closed, rooms merged | `CO2_ELEVATED` ×3, `CO2_CRITICAL` ×3, `OVER_CAPACITY` ×1 |
| `construction_theft_geofence` | excavator trailered off site, engine off | `GEOFENCE_EXIT` ×1 |
| `healthcare_patient_deterioration` | post-op sepsis-like decline | five NEWS2 red flags, once each |
| `energy_grid_overvoltage` | solar back-feed + meter tamper | `OVERVOLTAGE` ×1, `METER_TAMPER` ×1 |
| `cold_chain_reefer_failure` | reefer failure, door opened, pallet dropped | excursion, door, shock — once each |
| `energy_load_test_burst` | 500 meters × 96 intervals = 48,000 payloads | throughput / backfill |

```powershell
telemetry-sim scenario vehicle_engine_overheat     # exit code 0 = expectations met, 2 = not met
telemetry-sim scenario --all                       # CI self-test
```

## Chaos injection

```json
"chaos": { "drop_rate": 0.03, "duplicate_rate": 0.05, "out_of_order_rate": 0.03,
           "null_rate": 0.02, "spike_rate": 0.01, "spike_factor": 3.0, "fields": ["coolant_temp"] }
```

These rates reproduce real fleet behaviour. Messages are lost. MQTT QoS 1 is *at-least-once*, so
duplicates happen. Messages can arrive out of order, sensors glitch, and outliers occur. Chaotic payloads are
tagged in the console, the CSV (`_chaos` column) and the stream (for example `[duplicate]`, `[null:…]`,
`[spike:…]`). The tags are never added to the payload itself.

## Sinks: where the data goes

| Sink | Config | Notes |
|---|---|---|
| `console` | `{"type": "console", "format": "summary" \| "json" \| "pretty", "every": 1, "alerts_only": false}` | Colour-coded alerts; summary lines show the fields you are testing first |
| `csv` | `{"type": "csv", "filename": "payloads.csv", "alerts_filename": "alerts.csv"}` | Flattened dotted columns (`Vehicle.Powertrain.FuelSystem.RelativeLevel`) plus `_device_id`, `_seq`, `_chaos` |
| `jsonl` | `{"type": "jsonl", "envelope": false}` | One payload per line, or with device/seq/chaos metadata |
| `webhook` | `{"type": "webhook", "url": "http://localhost:9000/ingest", "concurrency": 10, "retries": 2, "ordered": true}` | Parallel across devices, in order within a device; retries with backoff on 5xx/429 |
| `mqtt` | `{"type": "mqtt", "host": "localhost", "port": 1883, "qos": 1}` | Topic `dt/telemetry-lab/<domain>/<device_id>/<type>` (`dt/` = telemetry, per the [AWS whitepaper *Designing MQTT Topics for AWS IoT Core*](https://docs.aws.amazon.com/pdfs/whitepapers/latest/designing-mqtt-topics-aws-iot-core/designing-mqtt-topics-aws-iot-core.pdf)) |
| `memory` | `{"type": "memory"}` | Previews and tests |

Expected alerts go only to the console, the CSV and the run artifacts. They are never sent to the
webhook or MQTT, because sending the answers to the application under test would defeat the test.

**AWS IoT Core** uses the same MQTT sink with TLS and a device certificate. Mount the certificates into
the container; never commit them (they are git-ignored):

```json
{ "type": "mqtt", "host": "<prefix>-ats.iot.<region>.amazonaws.com", "port": 8883, "qos": 1,
  "client_id": "telemetry-lab-sim",
  "tls": { "ca_certs": "/certs/AmazonRootCA1.pem", "certfile": "/certs/device.pem.crt", "keyfile": "/certs/private.pem.key" } }
```

## Live open data: OpenSky Network

```powershell
telemetry-sim fetch-opensky --limit 10            # real aircraft over London / Channel / Benelux right now
telemetry-sim run flight --profiles-file flight_opensky_latest.json --devices 10 --limit 30 --period 1
```

Or use `POST /api/v1/opendata/opensky/fetch` from Postman. Real positions, altitudes, speeds and callsigns
become device profiles. The simulator then moves the aircraft forward from those values, and any timeline
you add (for example a 7700 emergency) is applied on top. Anonymous access is free (400 API credits per
day; a bounding box of ≤ 25 square degrees costs 1 credit). Set `OPENSKY_CLIENT_ID` / `OPENSKY_CLIENT_SECRET`
for higher limits.

## Bring your own schema

Any organisation can add a domain without writing Python. Copy
[`examples/custom_schema/greenhouse.json`](examples/custom_schema/greenhouse.json), then do one of the following:

- drop it into `schemas/custom/` (loaded at start-up), or
- `POST /api/v1/schemas/validate` to check it, then `POST /api/v1/schemas?persist=true` to register it.

Validation is strict and specific. Typos in parameters, unknown generators, unsafe expressions, missing
profile keys, bad alert fields and unknown names in expressions are all rejected with the exact path, for
example `environment.co2Ppm: mode 'random' needs both 'min' and 'max'`.

`GET /api/v1/schemas/{domain}/contract` returns a JSON Schema (draft 2020-12) that the team building the
consumer can use for contract tests.

## CLI reference

```text
telemetry-sim serve [--host 127.0.0.1] [--port 8000] [--reload]
telemetry-sim schemas | show <domain> | sample <domain> [-n 3] | contract <domain> [-o file]
telemetry-sim run <domain> [--limit N] [--period S] [--devices N] [--seed N] [--jitter F] [--tick S]
                  [--sink console|csv|jsonl|memory|webhook=URL|mqtt[=host:port]] ...
                  [--set FIELD.PARAM=VALUE] ... [--const FIELD=VALUE] ... [--chaos drop=0.05] ...
                  [--profiles-file F] [--config run.json] [--format summary|json|pretty] [--every N]
telemetry-sim scenarios | scenario <name> [--fast] [--quiet] | scenario --all
telemetry-sim verify --expected output/<run>/expected_alerts.jsonl --reported my_app_alerts.json [--seq-tolerance N]
telemetry-sim validate <schema.json> ...
telemetry-sim fetch-opensky [--bbox lamin,lomin,lamax,lomax] [--limit 20]
```

Press Ctrl+C during a run to stop it cleanly: sinks are flushed and the manifest is written.

## REST API reference

Interactive docs are at `http://localhost:8000/docs`.

| Method | Path | Purpose |
|---|---|---|
| GET | `/health`, `/api/v1/info` | Liveness; capabilities, limits, load errors |
| GET | `/api/v1/schemas` · `/{domain}` · `/{domain}/fields` · `/{domain}/sample` · `/{domain}/contract` | Explore domains |
| POST | `/api/v1/schemas/validate` · `/api/v1/schemas` | Validate / register a custom schema |
| POST | `/api/v1/preview` | Instant payloads + expected alerts (no pacing, nothing saved) |
| POST | `/api/v1/runs[?wait=true]` | Start a run |
| GET | `/api/v1/runs` · `/{id}[?wait=true]` · `/{id}/payloads` · `/{id}/alerts` · `/{id}/files[/{name}]` | Monitor and download |
| POST | `/api/v1/runs/{id}/stop` · `/{id}/verify` | Stop gracefully; grade your app |
| WS | `/api/v1/runs/{id}/stream[?alerts_only=true&every=N]` | Live `payload` / `alert` / `end` messages |
| GET/POST | `/api/v1/scenarios` · `/{name}` · `/{name}/run[?wait=true]` | Scenarios |
| POST/GET | `/api/v1/opendata/opensky/fetch` · `/api/v1/opendata/profiles` | Live open data |
| GET | `/dashboard` | Browser dashboard (live feed and oracle) |

## Project structure

```text
MQTT-Telemetry-Lab/
├── schemas/                 # 8 standards-based domain schemas (JSON)  + custom/
├── scenarios/               # 10 reproducible test scenarios with expected alerts
├── src/telemetry_sim/
│   ├── generators/          # inc/dec/stale/walk/random/sine, choice, ids, timestamps, faker, expr
│   ├── expressions.py       # safe AST-based expression language
│   ├── builder.py           # schema compiler, overrides, timeline patches, per-device builders
│   ├── alerts.py            # the alert oracle
│   ├── chaos.py             # network / sensor chaos
│   ├── engine.py            # asyncio engine (device tasks, pacing, dispatcher, streaming)
│   ├── runs.py              # run manager, limits, previews
│   ├── verify.py            # expected vs reported alerts
│   ├── contract.py          # JSON Schema contracts
│   ├── sinks/               # console, csv, jsonl, webhook, mqtt, memory
│   ├── opendata/opensky.py  # live aircraft
│   ├── api/                 # FastAPI routes, WebSocket, dashboard
│   └── cli.py               # telemetry-sim
├── examples/                # demo app under test + custom schema example
├── postman/                 # collection + environments (generated by scripts/)
├── tests/                   # pytest: unit, bundled-data contract tests, real-server integration
├── Dockerfile · docker-compose.yml · docker/mosquitto/
└── .github/workflows/ci.yml
```

## Testing & CI

```powershell
pytest                                   # ~110 tests: generators, oracle, engine, API, WebSocket, webhook loop
ruff check . ; ruff format --check .
python scripts/build_postman_collection.py   # regenerate the Postman collection after API changes
```

The bundled data is tested like code. Every scenario must meet its expectations, every schema must
compile and match its JSON-Schema contract, and the healthy baselines must stay quiet. The GitHub Actions
pipeline runs lint and tests on Python 3.11–3.13 with a real Mosquitto broker. It then builds the Docker
stack and runs the Postman collection against it with Newman.

## Corporate networks (TLS inspection)

If outbound HTTPS fails with *"self-signed certificate in certificate chain"*, a proxy on your network is
re-signing TLS traffic. The simulator checks certificates against the **operating-system trust store**
(using `truststore`), which normally already contains the corporate root CA. To use a specific bundle
instead, set `SIM_CA_BUNDLE=/path/ca.pem`.

Containers don't share your OS trust store. For Docker, export the proxy's CA chain to a file and pass it
as a BuildKit secret; it is never stored in an image layer. Bump `CORP_CA_ID` whenever you add or rotate the
CA, because BuildKit doesn't include secret contents in its cache key:

```powershell
# Windows: export the CA chain the proxy presents (sub-CA + root) to a file outside the repo
$tcp = New-Object Net.Sockets.TcpClient("opensky-network.org", 443)
$ssl = New-Object Net.Security.SslStream($tcp.GetStream(), $false, { $true }); $ssl.AuthenticateAsClient("opensky-network.org")
$chain = New-Object Security.Cryptography.X509Certificates.X509Chain; $null = $chain.Build($ssl.RemoteCertificate)
$pem = ""; for ($i = 1; $i -lt $chain.ChainElements.Count; $i++) { $pem += "-----BEGIN CERTIFICATE-----`n" + [Convert]::ToBase64String($chain.ChainElements[$i].Certificate.RawData, 'InsertLineBreaks') + "`n-----END CERTIFICATE-----`n" }
Set-Content "$env:TEMP\corp-ca-chain.crt" $pem -Encoding ascii

docker build --secret "id=corp_ca,src=$env:TEMP\corp-ca-chain.crt" --build-arg CORP_CA_ID=2026-12 -t mqtt-telemetry-lab:latest .
docker compose up -d --no-build
```

## Roadmap

- AWS-native targets: AWS IoT Core rules → IoT Events / CloudWatch alarms, with verification pulled from AWS.
- Device shadow and command topics (`cmd/…`) for two-way device simulation.
- Kafka and Amazon Kinesis sinks.
- Windowed rules (for example, "more than 5 transactions per minute") in the oracle.

## Standards & attribution

Schema field names follow these public specifications: COVESA Vehicle Signal Specification;
OpenSky Network REST API; Open Banking UK Read/Write API v3.1; Ed-Fi Data Standard (with the public "Grand Bend ISD"
sample identifiers); ISO/TS 15143-3 (AEMP 2.0); SAE J1939; HL7 FHIR R4 with LOINC and UCUM; RCP NEWS2;
IEC 62056 OBIS; EN 50160; ANSI/NEMA C84.1; GS1 EPCIS 2.0 / CBV. Links are in each schema's `standards` block.
Live flight data: **The OpenSky Network, https://opensky-network.org**.

All generated data is **synthetic**. It contains no real people, accounts or patients, and is intended for
testing only. This project is not affiliated with or endorsed by any of the standards bodies above.

## License

[MIT](LICENSE) © 2026 Karthik. You may use, modify and redistribute this project, including commercially, as long as the copyright notice is kept. It is provided as is, without warranty.
