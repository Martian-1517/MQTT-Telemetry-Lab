from __future__ import annotations

import contextlib
from typing import Any

from fastapi import APIRouter, Body, Depends, Query, Request, WebSocket, WebSocketDisconnect, status
from fastapi.responses import FileResponse, JSONResponse

from telemetry_sim.api import deps
from telemetry_sim.engine import SimulationRun
from telemetry_sim.models import RunConfig
from telemetry_sim.registry import NotFoundError
from telemetry_sim.runs import RunManager
from telemetry_sim.utils import dumps, ensure_safe_filename
from telemetry_sim.verify import VerifyRequest, verify_alerts

router = APIRouter(prefix="/api/v1", tags=["runs"])

RUN_EXAMPLES = {
    "minimal": {
        "summary": "Minimal: 10 vehicle payloads, 1 per second, to the console",
        "value": {"domain": "vehicle", "limit": 10, "period": 1},
    },
    "inc_dec_stale": {
        "summary": "Override behaviours: CO2 inc, temperature stale, CSV output",
        "value": {
            "domain": "school",
            "devices": 3,
            "limit": 60,
            "period": 0.5,
            "seed": 7,
            "sinks": ["console", "csv"],
            "overrides": {
                "co2": {"mode": "inc", "step": 25},
                "temperature": {"mode": "stale", "start": 21.5},
                "pm25": {"mode": "dec", "step": 0.2, "min": 0},
            },
        },
    },
    "fault_injection": {
        "summary": "Timeline fault on one device + chaos + webhook to the app under test",
        "value": {
            "domain": "vehicle",
            "devices": 5,
            "limit": 40,
            "period": 0.25,
            "seed": 1517,
            "timeline": [
                {"at": 10, "field": "coolant_temp", "devices": [0], "set": {"mode": "inc", "step": 2.5}}
            ],
            "chaos": {"duplicate_rate": 0.05, "drop_rate": 0.02},
            "sinks": ["console", {"type": "webhook", "url": "http://localhost:9000/ingest"}],
        },
    },
    "burst_backfill": {
        "summary": "Burst: 100 devices x 1000 payloads as fast as possible into CSV",
        "value": {"domain": "energy", "devices": 100, "limit": 1000, "period": 0, "sinks": ["csv"]},
    },
}


def _summary(request: Request, run: SimulationRun) -> dict[str, Any]:
    return {**run.summary(), "links": deps.run_links(request, run.run_id)}


@router.post("/preview", summary="Generate payloads instantly and return them (no pacing, no files)")
async def preview(
    config: RunConfig = Body(..., openapi_examples=RUN_EXAMPLES), manager: RunManager = Depends(deps.manager)
) -> dict[str, Any]:
    return await manager.preview(config)


@router.post("/runs", status_code=status.HTTP_202_ACCEPTED, summary="Start a simulation run")
async def start_run(
    request: Request,
    config: RunConfig = Body(..., openapi_examples=RUN_EXAMPLES),
    wait: bool = Query(False, description="Block until the run finishes (handy in CI / Postman tests)"),
    timeout: float = Query(300, gt=0, le=3600),
    manager: RunManager = Depends(deps.manager),
) -> JSONResponse:
    run = await manager.start(config)
    if wait and await run.wait(timeout):
        return JSONResponse(status_code=200, content=_summary(request, run))
    return JSONResponse(status_code=202, content=_summary(request, run))


@router.get("/runs", summary="List runs (newest first)")
async def list_runs(request: Request, manager: RunManager = Depends(deps.manager)) -> dict[str, Any]:
    keys = ("run_id", "name", "status", "domain", "devices", "limit", "progress", "seed", "created_at")
    items = []
    for run in manager.all():
        summary = run.summary()
        items.append(
            {key: summary[key] for key in keys}
            | {"alerts": run.stats.alerts, "self": deps.run_links(request, run.run_id)["self"]}
        )
    return {"count": len(items), "active": len(manager.active()), "runs": items}


@router.get("/runs/{run_id}", summary="Run status, progress and statistics")
async def get_run(
    run_id: str,
    request: Request,
    wait: bool = Query(False, description="Block until the run has finished (or the timeout expires)"),
    timeout: float = Query(60, gt=0, le=3600),
    manager: RunManager = Depends(deps.manager),
) -> dict[str, Any]:
    run = manager.get(run_id)
    if wait:
        await run.wait(timeout)
    return _summary(request, run)


@router.post("/runs/{run_id}/stop", summary="Stop a run gracefully (sinks are flushed)")
async def stop_run(
    run_id: str, request: Request, manager: RunManager = Depends(deps.manager)
) -> dict[str, Any]:
    return _summary(request, await manager.stop(run_id))


@router.get("/runs/{run_id}/alerts", summary="Expected alerts (the oracle) for a run")
async def get_alerts(
    run_id: str,
    rule_id: str | None = Query(None),
    device_id: str | None = Query(None),
    severity: str | None = Query(None),
    limit: int = Query(1000, ge=1, le=100_000),
    offset: int = Query(0, ge=0),
    manager: RunManager = Depends(deps.manager),
) -> dict[str, Any]:
    run = manager.get(run_id)
    alerts = [
        alert
        for alert in run.expected_alerts
        if (rule_id is None or alert.rule_id == rule_id)
        and (device_id is None or alert.device_id == device_id)
        and (severity is None or alert.severity == severity)
    ]
    return {
        "run_id": run_id,
        "status": run.status.value,
        "total": len(alerts),
        "by_rule": dict(run.stats.alerts_by_rule),
        "alerts": [alert.to_dict() for alert in alerts[offset : offset + limit]],
    }


@router.get("/runs/{run_id}/payloads", summary="Most recent payloads of a run (ring buffer)")
async def get_payloads(
    run_id: str,
    limit: int = Query(20, ge=1, le=1000),
    device_id: str | None = Query(None),
    manager: RunManager = Depends(deps.manager),
) -> dict[str, Any]:
    run = manager.get(run_id)
    items = [e for e in run.recent if device_id is None or e.device_id == device_id][-limit:]
    return {"run_id": run_id, "count": len(items), "payloads": [e.envelope() for e in items]}


@router.post(
    "/runs/{run_id}/verify", summary="Compare the alerts your application raised with the expected ones"
)
async def verify(
    run_id: str, body: VerifyRequest, manager: RunManager = Depends(deps.manager)
) -> dict[str, Any]:
    run = manager.get(run_id)
    report = verify_alerts(run.expected_alerts, body)
    if not run.status.finished:
        report["warning"] = "run is still in progress - expected alerts are incomplete"
    return {"run_id": run_id, "run_status": run.status.value, **report}


@router.get("/runs/{run_id}/files", summary="Files written by a run")
async def list_files(
    run_id: str, request: Request, manager: RunManager = Depends(deps.manager)
) -> dict[str, Any]:
    run = manager.get(run_id)
    base = deps.run_links(request, run_id)["files"]
    files = []
    for name in run.files():
        path = run.output_dir / name
        if path.is_file():
            files.append({"name": name, "bytes": path.stat().st_size, "download": f"{base}/{name}"})
    return {"run_id": run_id, "directory": str(run.output_dir), "files": files}


@router.get("/runs/{run_id}/files/{filename}", summary="Download a run file (CSV / JSONL / manifest)")
async def download(run_id: str, filename: str, manager: RunManager = Depends(deps.manager)) -> FileResponse:
    run = manager.get(run_id)
    try:
        name = ensure_safe_filename(filename)
    except ValueError:
        raise NotFoundError(f"file {filename!r} not found") from None
    path = run.output_dir / name
    if name not in run.files() or not path.is_file():
        raise NotFoundError(f"file {filename!r} not found for run {run_id}")
    media = {"csv": "text/csv", "jsonl": "application/x-ndjson", "json": "application/json"}
    return FileResponse(
        path, media_type=media.get(name.rsplit(".", 1)[-1], "application/octet-stream"), filename=name
    )


@router.websocket("/runs/{run_id}/stream")
async def stream(
    websocket: WebSocket,
    run_id: str,
    alerts_only: bool = False,
    every: int = 1,
) -> None:
    """Live feed of ``payload`` / ``alert`` / ``end`` messages for a run."""
    manager = deps.ws_manager(websocket)
    await websocket.accept()
    try:
        run = manager.get(run_id)
    except NotFoundError as exc:
        await websocket.send_text(dumps({"type": "error", "detail": str(exc)}))
        await websocket.close(code=4404)
        return
    queue = run.subscribe()
    seen = 0
    try:
        await websocket.send_text(dumps({"type": "hello", "run": run.summary()}))
        while True:
            message = await queue.get()
            if message["type"] == "payload":
                seen += 1
                if alerts_only or (every > 1 and (seen - 1) % every):
                    continue
            await websocket.send_text(dumps(message))
            if message["type"] == "end":
                break
    except WebSocketDisconnect:
        pass
    finally:
        run.unsubscribe(queue)
    with contextlib.suppress(Exception):
        await websocket.close()
