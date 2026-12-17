from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field, field_validator

from telemetry_sim.api import deps
from telemetry_sim.opendata import opensky
from telemetry_sim.settings import Settings
from telemetry_sim.utils import ensure_safe_filename

router = APIRouter(prefix="/api/v1/opendata", tags=["open data"])


class OpenSkyFetchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bbox: list[float] | None = Field(
        default=list(opensky.DEFAULT_BBOX),
        description="[lamin, lomin, lamax, lomax]; <= 25 square degrees costs 1 OpenSky credit; "
        "null = whole world.",
    )
    limit: int = Field(default=20, ge=1, le=500, description="Maximum number of aircraft to keep.")
    filename: str = opensky.DEFAULT_FILENAME

    @field_validator("bbox")
    @classmethod
    def _bbox(cls, value: list[float] | None) -> list[float] | None:
        opensky.validate_bbox(value)
        return value

    @field_validator("filename")
    @classmethod
    def _filename(cls, value: str) -> str:
        return ensure_safe_filename(value)


@router.post("/opensky/fetch", summary="Fetch live aircraft from OpenSky and save them as flight profiles")
async def fetch_opensky(
    body: OpenSkyFetchRequest, settings: Settings = Depends(deps.settings)
) -> dict[str, Any]:
    return await opensky.fetch_opensky_profiles(
        settings.profiles_dir,
        bbox=tuple(body.bbox) if body.bbox else None,  # type: ignore[arg-type]
        limit=body.limit,
        filename=body.filename,
        client_id=settings.opensky_client_id,
        client_secret=settings.opensky_client_secret,
    )


@router.get("/profiles", summary="Profile files available for 'profiles_file'")
async def list_profiles(settings: Settings = Depends(deps.settings)) -> dict[str, Any]:
    files = []
    directory = settings.profiles_dir
    for path in sorted(directory.glob("*.json")) if directory.is_dir() else []:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        profiles = data.get("profiles", []) if isinstance(data, dict) else data
        files.append(
            {
                "file": path.name,
                "profiles": len(profiles) if isinstance(profiles, list) else 0,
                "domain": data.get("domain") if isinstance(data, dict) else None,
                "fetched_at": data.get("fetched_at") if isinstance(data, dict) else None,
            }
        )
    return {"directory": str(directory), "files": files}
