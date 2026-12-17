from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, Query, status

from telemetry_sim.api import deps
from telemetry_sim.builder import CompiledSchema
from telemetry_sim.contract import build_contract, describe_fields
from telemetry_sim.models import RunConfig
from telemetry_sim.registry import SchemaRegistry
from telemetry_sim.runs import RunManager
from telemetry_sim.schema import DomainSchema

router = APIRouter(prefix="/api/v1/schemas", tags=["schemas"])


@router.get("", summary="List all domain schemas")
async def list_schemas(registry: SchemaRegistry = Depends(deps.schemas)) -> dict[str, Any]:
    return {
        "count": len(registry.domains()),
        "schemas": [schema.summary() for schema in registry.all()],
        "load_errors": registry.errors,
    }


@router.post("/validate", summary="Validate a schema without registering it")
async def validate_schema(raw: dict[str, Any] = Body(...)) -> dict[str, Any]:
    schema = DomainSchema.model_validate(raw)
    compiled = CompiledSchema(schema)
    return {"valid": True, "summary": schema.summary(), "fields": describe_fields(compiled)}


@router.post("", status_code=status.HTTP_201_CREATED, summary="Register a custom domain schema")
async def register_schema(
    raw: dict[str, Any] = Body(...),
    persist: bool = Query(False, description="Also save it to schemas/custom/<domain>.json"),
    overwrite: bool = Query(False, description="Replace an existing domain with the same name"),
    registry: SchemaRegistry = Depends(deps.schemas),
) -> dict[str, Any]:
    schema, path = registry.register(raw, persist=persist, overwrite=overwrite)
    return {"domain": schema.domain, "persisted_to": str(path) if path else None, "summary": schema.summary()}


@router.get("/{domain}", summary="Full schema definition (payload template + alert rules)")
async def get_schema(domain: str, registry: SchemaRegistry = Depends(deps.schemas)) -> dict[str, Any]:
    schema = registry.get(domain)
    return {"source": registry.source(domain), **schema.model_dump(mode="json", exclude_none=True)}


@router.get("/{domain}/fields", summary="Generated fields, aliases and behaviours (override targets)")
async def get_fields(domain: str, registry: SchemaRegistry = Depends(deps.schemas)) -> dict[str, Any]:
    compiled = CompiledSchema(registry.get(domain))
    return {"domain": domain, "fields": describe_fields(compiled)}


@router.get("/{domain}/sample", summary="Instant sample payloads (no run, no files)")
async def sample(
    domain: str,
    count: int = Query(3, ge=1, le=100, description="Payloads per device"),
    devices: int = Query(1, ge=1, le=20),
    seed: int | None = Query(None),
    envelope: bool = Query(False, description="Include device/seq/chaos metadata"),
    manager: RunManager = Depends(deps.manager),
) -> dict[str, Any]:
    result = await manager.preview(RunConfig(domain=domain, limit=count, devices=devices, seed=seed))
    if not envelope:
        result["payloads"] = [item["payload"] for item in result["payloads"]]
    return result


@router.get("/{domain}/contract", summary="JSON Schema (2020-12) contract of the payloads")
async def contract(domain: str, manager: RunManager = Depends(deps.manager)) -> dict[str, Any]:
    schema = manager.schemas.get(domain)
    devices = max(1, min(3, len(schema.profiles)))
    preview = await manager.preview(RunConfig(domain=domain, limit=20, devices=devices, seed=1))
    return build_contract(CompiledSchema(schema), [item["payload"] for item in preview["payloads"]])
