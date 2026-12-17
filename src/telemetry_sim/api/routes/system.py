from __future__ import annotations

import importlib.util
from typing import Any

from fastapi import APIRouter, Depends

from telemetry_sim import __version__
from telemetry_sim.api import deps
from telemetry_sim.generators import GENERATORS
from telemetry_sim.runs import RunManager
from telemetry_sim.schema import ConditionOp

router = APIRouter(tags=["system"])


@router.get("/health", summary="Liveness / readiness probe")
async def health(manager: RunManager = Depends(deps.manager)) -> dict[str, Any]:
    return {
        "status": "ok",
        "version": __version__,
        "schemas": len(manager.schemas.domains()),
        "scenarios": len(manager.scenarios.names()),
        "active_runs": len(manager.active()),
    }


@router.get("/api/v1/info", summary="Capabilities, limits and configuration")
async def info(manager: RunManager = Depends(deps.manager)) -> dict[str, Any]:
    s = manager.settings
    return {
        "version": __version__,
        "domains": manager.schemas.domains(),
        "scenarios": manager.scenarios.names(),
        "generators": sorted(GENERATORS),
        "numeric_modes": ["inc", "dec", "stale", "random", "walk", "sine"],
        "alert_operators": list(ConditionOp.__args__),  # type: ignore[attr-defined]
        "sinks": ["console", "csv", "jsonl", "webhook", "mqtt", "memory"],
        "mqtt_available": importlib.util.find_spec("aiomqtt") is not None,
        "limits": {
            "max_devices": s.max_devices,
            "max_payloads_per_run": s.max_payloads_per_run,
            "max_active_runs": s.max_active_runs,
        },
        "directories": {
            "schemas": str(s.schemas_dir),
            "scenarios": str(s.scenarios_dir),
            "output": str(s.output_dir),
            "profiles": str(s.profiles_dir),
        },
        "load_errors": {"schemas": manager.schemas.errors, "scenarios": manager.scenarios.errors},
    }
