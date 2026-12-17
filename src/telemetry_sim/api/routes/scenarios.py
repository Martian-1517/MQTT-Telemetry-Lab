from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, Query, Request
from fastapi.responses import JSONResponse

from telemetry_sim.api import deps
from telemetry_sim.registry import ScenarioRegistry
from telemetry_sim.runs import RunManager

router = APIRouter(prefix="/api/v1/scenarios", tags=["scenarios"])


@router.get("", summary="List ready-made test scenarios")
async def list_scenarios(registry: ScenarioRegistry = Depends(deps.scenarios)) -> dict[str, Any]:
    return {
        "count": len(registry.names()),
        "scenarios": [scenario.summary() for scenario in registry.all()],
        "load_errors": registry.errors,
    }


@router.get("/{name}", summary="Scenario definition")
async def get_scenario(name: str, registry: ScenarioRegistry = Depends(deps.scenarios)) -> dict[str, Any]:
    return registry.get(name).model_dump(mode="json", exclude_none=True)


@router.post("/{name}/run", summary="Run a scenario (optionally patch its run config)")
async def run_scenario(
    name: str,
    request: Request,
    patch: dict[str, Any] | None = Body(
        None,
        examples=[{"period": 0, "sinks": ["console", "csv"]}],
        description="Fields merged into the scenario's run config, e.g. a different period or sinks.",
    ),
    wait: bool = Query(False, description="Block until finished; the response then includes scenario_check"),
    timeout: float = Query(300, gt=0, le=3600),
    manager: RunManager = Depends(deps.manager),
) -> JSONResponse:
    run = await manager.start_scenario(name, patch)
    finished = wait and await run.wait(timeout)
    return JSONResponse(
        status_code=200 if finished else 202,
        content={**run.summary(), "links": deps.run_links(request, run.run_id)},
    )
