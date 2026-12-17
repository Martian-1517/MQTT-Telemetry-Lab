"""Seed the flight schema with *real* aircraft from the OpenSky Network.

``GET https://opensky-network.org/api/states/all`` returns live ADS-B state vectors. They are
converted into device profiles (``data/profiles/*.json``) so a simulation starts from real
positions, altitudes, speeds and callsigns, then evolves them (and injects your scenarios).

Anonymous access is allowed (400 API credits/day per IP; a bounding box of <= 25 square
degrees costs 1 credit). Set ``OPENSKY_CLIENT_ID`` / ``OPENSKY_CLIENT_SECRET`` to use the
OAuth2 client-credentials flow for higher limits.
Data attribution: The OpenSky Network, https://opensky-network.org
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx

from telemetry_sim import __version__
from telemetry_sim.tls import outbound_ssl_context
from telemetry_sim.utils import ensure_safe_filename, isoformat_z, utcnow

STATES_URL = "https://opensky-network.org/api/states/all"
TOKEN_URL = "https://auth.opensky-network.org/auth/realms/opensky-network/protocol/openid-connect/token"
#: lamin, lomin, lamax, lomax - London / Channel / Benelux, 24 square degrees (1 credit).
DEFAULT_BBOX: tuple[float, float, float, float] = (49.5, -2.5, 53.5, 3.5)
DEFAULT_FILENAME = "flight_opensky_latest.json"
MIN_ALTITUDE_M = 500.0


class OpenSkyError(RuntimeError):
    pass


def validate_bbox(bbox: tuple[float, float, float, float] | list[float] | None) -> tuple[float, ...] | None:
    if bbox is None:
        return None
    if len(bbox) != 4:
        raise ValueError("bbox must be [lamin, lomin, lamax, lomax]")
    lamin, lomin, lamax, lomax = (float(v) for v in bbox)
    if not (-90 <= lamin < lamax <= 90 and -180 <= lomin < lomax <= 180):
        raise ValueError("bbox must satisfy -90 <= lamin < lamax <= 90 and -180 <= lomin < lomax <= 180")
    return (lamin, lomin, lamax, lomax)


async def _access_token(client: httpx.AsyncClient, client_id: str, client_secret: str) -> str:
    response = await client.post(
        TOKEN_URL,
        data={"grant_type": "client_credentials", "client_id": client_id, "client_secret": client_secret},
    )
    if response.status_code != 200:
        raise OpenSkyError(f"OpenSky token request failed with HTTP {response.status_code}")
    return response.json()["access_token"]


async def fetch_states(
    bbox: tuple[float, float, float, float] | None = DEFAULT_BBOX,
    *,
    client_id: str | None = None,
    client_secret: str | None = None,
    timeout: float = 20.0,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    params: dict[str, Any] = {"extended": 1}
    checked = validate_bbox(bbox)
    if checked:
        params.update(lamin=checked[0], lomin=checked[1], lamax=checked[2], lomax=checked[3])
    headers = {"User-Agent": f"mqtt-telemetry-lab/{__version__}"}
    verify = outbound_ssl_context() if transport is None else True
    async with httpx.AsyncClient(
        timeout=timeout, transport=transport, headers=headers, verify=verify
    ) as client:
        if client_id and client_secret:
            headers["Authorization"] = f"Bearer {await _access_token(client, client_id, client_secret)}"
        try:
            response = await client.get(STATES_URL, params=params, headers=headers)
        except httpx.HTTPError as exc:
            raise OpenSkyError(f"could not reach OpenSky: {type(exc).__name__}: {exc}") from exc
    if response.status_code == 429:
        retry = response.headers.get("X-Rate-Limit-Retry-After-Seconds", "?")
        raise OpenSkyError(f"OpenSky API credits exhausted (HTTP 429); retry after {retry} s")
    if response.status_code != 200:
        raise OpenSkyError(f"OpenSky returned HTTP {response.status_code}")
    return response.json()


def states_to_profiles(data: dict[str, Any], limit: int = 25) -> list[dict[str, Any]]:
    """Convert OpenSky state-vector rows into ``flight`` schema profiles (airborne aircraft only)."""
    profiles: list[dict[str, Any]] = []
    for state in data.get("states") or []:
        if not isinstance(state, list) or len(state) < 17:
            continue
        icao24, callsign, country, _tpos, _contact, lon, lat, baro_alt, on_ground, velocity, track = state[
            :11
        ]
        squawk = state[14]
        category = state[17] if len(state) > 17 and isinstance(state[17], int) else 0
        if on_ground or None in (icao24, lat, lon, baro_alt, velocity, track) or baro_alt < MIN_ALTITUDE_M:
            continue
        profiles.append(
            {
                "icao24": str(icao24).strip().lower(),
                "callsign": (callsign or "").strip() or "UNKNOWN",
                "origin_country": country or "Unknown",
                "latitude": round(float(lat), 5),
                "longitude": round(float(lon), 5),
                "baro_altitude": round(float(baro_alt), 2),
                "velocity": round(float(velocity), 2),
                "true_track": round(float(track), 2),
                "squawk": squawk or "2000",
                "category": category,
            }
        )
        if len(profiles) >= limit:
            break
    return profiles


def save_profiles(
    profiles: list[dict[str, Any]],
    directory: Path,
    *,
    filename: str = DEFAULT_FILENAME,
    bbox: tuple[float, ...] | None = None,
    snapshot_time: int | None = None,
) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / ensure_safe_filename(filename)
    document = {
        "source": "OpenSky Network REST API - GET /states/all",
        "attribution": "The OpenSky Network, https://opensky-network.org",
        "fetched_at": isoformat_z(utcnow()),
        "snapshot_time": snapshot_time,
        "bbox": list(bbox) if bbox else None,
        "domain": "flight",
        "profiles": profiles,
    }
    path.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    return path


async def fetch_opensky_profiles(
    directory: Path,
    *,
    bbox: tuple[float, float, float, float] | None = DEFAULT_BBOX,
    limit: int = 25,
    filename: str = DEFAULT_FILENAME,
    client_id: str | None = None,
    client_secret: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    data = await fetch_states(bbox, client_id=client_id, client_secret=client_secret, transport=transport)
    profiles = states_to_profiles(data, limit=limit)
    if not profiles:
        raise OpenSkyError(
            "OpenSky returned no airborne aircraft for that bounding box - try a larger/busier area"
        )
    path = save_profiles(
        profiles, directory, filename=filename, bbox=validate_bbox(bbox), snapshot_time=data.get("time")
    )
    return {
        "saved_to": str(path),
        "profiles_file": path.name,
        "count": len(profiles),
        "snapshot_time": data.get("time"),
        "aircraft_in_response": len(data.get("states") or []),
        "profiles": profiles,
        "use_with": {"domain": "flight", "profiles_file": path.name, "devices": len(profiles)},
    }
