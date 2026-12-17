"""A tiny *application under test*: ingests vehicle telemetry over HTTP and raises alerts.

This stands in for YOUR IoT backend. The simulator's webhook sink POSTs payloads here; the
app applies its own alert logic; ``GET /alerts`` returns what it raised in exactly the format
``POST /api/v1/runs/{run_id}/verify`` expects - so the simulator can grade it.

Run it::

    uvicorn examples.alert_consumer.app:app --port 9000

Make it buggy on purpose and watch the verifier catch it::

    CONSUMER_OVERHEAT_THRESHOLD=115   # wrong threshold      -> late / missed alerts
    CONSUMER_DEBOUNCE=1               # no debounce          -> false alarms on spikes
    CONSUMER_DEDUPE=false             # no de-duplication    -> duplicate alerts with chaos
"""

from __future__ import annotations

import os
from typing import Any

from fastapi import FastAPI, Request

OVERHEAT_C = float(os.getenv("CONSUMER_OVERHEAT_THRESHOLD", "110"))
DEBOUNCE = int(os.getenv("CONSUMER_DEBOUNCE", "2"))
LOW_FUEL_PCT = float(os.getenv("CONSUMER_LOW_FUEL_THRESHOLD", "10"))
DEDUPE = os.getenv("CONSUMER_DEDUPE", "true").lower() != "false"

app = FastAPI(title="Demo alert consumer (application under test)", version="1.0.0")

_devices: dict[str, dict[str, Any]] = {}
_seen: set[str] = set()
_raised: list[dict[str, Any]] = []
_stats = {"received": 0, "duplicates_ignored": 0}


def _get(data: Any, *keys: str) -> Any:
    for key in keys:
        if not isinstance(data, dict):
            return None
        data = data.get(key)
    return data


def _raise(rule_id: str, device_id: str, seq: int | None, message_id: str | None, value: Any) -> None:
    _raised.append(
        {"rule_id": rule_id, "device_id": device_id, "seq": seq, "message_id": message_id, "value": value}
    )


@app.post("/ingest")
async def ingest(request: Request) -> dict[str, str]:
    payload = await request.json()
    _stats["received"] += 1
    message_id = payload.get("messageId")
    if DEDUPE and message_id is not None:
        if message_id in _seen:
            _stats["duplicates_ignored"] += 1
            return {"status": "duplicate-ignored"}
        _seen.add(message_id)
    seq_header = request.headers.get("X-Simulator-Seq")
    seq = int(seq_header) if seq_header and seq_header.isdigit() else None
    vehicle = payload.get("Vehicle", {})
    device_id = _get(vehicle, "VehicleIdentification", "VIN") or request.headers.get(
        "X-Simulator-Device-Id", "?"
    )
    state = _devices.setdefault(device_id, {"streak": 0, "overheat": False, "low_fuel": False, "dtc": False})

    coolant = _get(vehicle, "Powertrain", "CombustionEngine", "EngineCoolant", "Temperature")
    if isinstance(coolant, int | float):  # null / missing readings are ignored, not treated as normal
        state["streak"] = state["streak"] + 1 if coolant >= OVERHEAT_C else 0
        if state["streak"] >= DEBOUNCE and not state["overheat"]:
            state["overheat"] = True
            _raise("ENGINE_OVERHEAT", device_id, seq, message_id, coolant)
        elif coolant < OVERHEAT_C:
            state["overheat"] = False

    fuel = _get(vehicle, "Powertrain", "FuelSystem", "RelativeLevel")
    if isinstance(fuel, int | float):
        if fuel <= LOW_FUEL_PCT and not state["low_fuel"]:
            state["low_fuel"] = True
            _raise("LOW_FUEL", device_id, seq, message_id, fuel)
        elif fuel > LOW_FUEL_PCT:
            state["low_fuel"] = False

    dtcs = _get(vehicle, "OBD", "DTCList")
    if isinstance(dtcs, list):
        if dtcs and not state["dtc"]:
            state["dtc"] = True
            _raise("DTC_PRESENT", device_id, seq, message_id, dtcs)
        elif not dtcs:
            state["dtc"] = False
    return {"status": "ok"}


@app.get("/alerts")
async def alerts() -> dict[str, Any]:
    """Alerts raised so far - POST this body to the simulator's /verify endpoint."""
    return {"reported": _raised}


@app.get("/stats")
async def stats() -> dict[str, Any]:
    return {
        **_stats,
        "devices": len(_devices),
        "alerts": len(_raised),
        "config": {
            "overheat_c": OVERHEAT_C,
            "debounce": DEBOUNCE,
            "low_fuel_pct": LOW_FUEL_PCT,
            "dedupe": DEDUPE,
        },
    }


@app.delete("/alerts")
async def reset() -> dict[str, str]:
    _devices.clear()
    _seen.clear()
    _raised.clear()
    _stats.update(received=0, duplicates_ignored=0)
    return {"status": "reset"}


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}
