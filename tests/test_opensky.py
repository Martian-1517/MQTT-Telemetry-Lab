from __future__ import annotations

import json

import httpx
import pytest

from telemetry_sim.opendata import opensky

STATES = {
    "time": 1797432762,
    "states": [
        [
            "40697b",
            "BAW343E ",
            "United Kingdom",
            1797432761,
            1797432762,
            0.92,
            50.74,
            7405.6,
            False,
            209.1,
            317.5,
            -0.2,
            None,
            7466.6,
            "6775",
            False,
            0,
            4,
        ],
        [
            "3c5ee7",
            "EWG6KJ  ",
            "Germany",
            1797432761,
            1797432762,
            0.0,
            51.6,
            300.0,
            False,
            80.0,
            90.0,
            2.0,
            None,
            310.0,
            None,
            False,
            0,
        ],  # below MIN_ALTITUDE_M
        [
            "4ca7b5",
            "RYR8LK  ",
            "Ireland",
            1797432761,
            1797432762,
            -4.8,
            53.6,
            0.0,
            True,
            5.0,
            10.0,
            0.0,
            None,
            0.0,
            "1000",
            False,
            0,
        ],  # on the ground
        [
            "aa9300",
            None,
            "United States",
            None,
            1797432762,
            -1.2,
            53.3,
            9753.6,
            False,
            252.4,
            120.0,
            0.0,
            None,
            9800.0,
            None,
            False,
            0,
        ],
    ],
}


def test_states_become_airborne_profiles():
    profiles = opensky.states_to_profiles(STATES)
    assert [p["icao24"] for p in profiles] == ["40697b", "aa9300"]
    assert profiles[0]["callsign"] == "BAW343E" and profiles[0]["category"] == 4
    assert profiles[1]["callsign"] == "UNKNOWN" and profiles[1]["squawk"] == "2000"


async def test_fetch_saves_profiles_for_the_flight_schema(tmp_path):
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(request.url.params)
        return httpx.Response(200, json=STATES)

    result = await opensky.fetch_opensky_profiles(tmp_path, limit=5, transport=httpx.MockTransport(handler))
    assert seen["lamin"] == "49.5" and seen["extended"] == "1"
    saved = json.loads((tmp_path / opensky.DEFAULT_FILENAME).read_text(encoding="utf-8"))
    assert result["count"] == 2 and saved["domain"] == "flight" and "OpenSky" in saved["attribution"]


async def test_rate_limit_is_reported(tmp_path):
    transport = httpx.MockTransport(
        lambda request: httpx.Response(429, headers={"X-Rate-Limit-Retry-After-Seconds": "3600"})
    )
    with pytest.raises(opensky.OpenSkyError, match="retry after 3600"):
        await opensky.fetch_opensky_profiles(tmp_path, transport=transport)
