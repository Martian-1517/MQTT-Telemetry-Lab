"""End-to-end tests against real HTTP servers (uvicorn), WebSockets and (optionally) MQTT."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import socket
import sys
from collections.abc import AsyncIterator

import httpx
import pytest
import uvicorn
import websockets

from telemetry_sim.api.app import create_app


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@contextlib.asynccontextmanager
async def serve(app) -> AsyncIterator[str]:
    port = free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    task = asyncio.create_task(server.serve())
    while not server.started:
        if task.done():
            task.result()
        await asyncio.sleep(0.02)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        await task


async def test_websocket_stream_delivers_payloads_alerts_and_end(settings):
    async with serve(create_app(settings)) as base, httpx.AsyncClient(base_url=base) as http:
        run = (
            await http.post("/api/v1/scenarios/flight_emergency_descent/run", json={"period": 0.02})
        ).json()
        counts: dict[str, int] = {}
        async with websockets.connect(run["links"]["stream"]) as ws:
            async for raw in ws:
                message = json.loads(raw)
                counts[message["type"]] = counts.get(message["type"], 0) + 1
                if message["type"] == "end":
                    assert message["run"]["scenario_check"]["passed"] is True
                    break
        assert counts["hello"] == 1 and counts["alert"] == 2 and counts["payload"] > 0


@pytest.mark.parametrize(("threshold", "verdict"), [(110.0, "PASS"), (115.0, "FAIL")])
async def test_webhook_to_application_under_test(settings, monkeypatch, threshold, verdict):
    """The portfolio story: the simulator grades a real HTTP consumer - and catches a wrong threshold."""
    from examples.alert_consumer import app as consumer

    monkeypatch.setattr(consumer, "OVERHEAT_C", threshold)
    async with (
        serve(create_app(settings)) as sim,
        serve(consumer.app) as app_under_test,
        httpx.AsyncClient(timeout=30) as http,
    ):
        await http.delete(f"{app_under_test}/alerts")
        patch = {
            "period": 0,
            "sinks": [{"type": "webhook", "url": f"{app_under_test}/ingest"}],
            "chaos": {"duplicate_rate": 0.1},
        }
        run = (
            await http.post(f"{sim}/api/v1/scenarios/vehicle_engine_overheat/run?wait=true", json=patch)
        ).json()
        assert run["sinks"][0]["failed"] == 0
        reported = (await http.get(f"{app_under_test}/alerts")).json()
        report = (await http.post(f"{sim}/api/v1/runs/{run['run_id']}/verify", json=reported)).json()
        assert report["verdict"] == verdict, report


@pytest.mark.skipif(not os.getenv("MQTT_TEST_HOST"), reason="set MQTT_TEST_HOST to run against a real broker")
@pytest.mark.skipif(
    sys.platform == "win32", reason="aiomqtt needs a selector event loop (covered in CI on Linux)"
)
async def test_mqtt_sink_publishes_to_broker(manager):
    import aiomqtt

    from telemetry_sim.models import RunConfig

    host = os.environ["MQTT_TEST_HOST"]
    received: list[str] = []
    async with aiomqtt.Client(host) as subscriber:
        await subscriber.subscribe("dt/telemetry-lab/vehicle/#", qos=1)
        run = manager.create(
            RunConfig(
                domain="vehicle",
                devices=2,
                limit=5,
                period=0,
                seed=1,
                sinks=[{"type": "mqtt", "host": host, "qos": 1}],
            )
        )
        await run.execute()
        assert run.status.value == "completed", run.error

        async def collect() -> None:
            async for message in subscriber.messages:
                received.append(str(message.topic))
                if len(received) == 10:
                    return

        await asyncio.wait_for(collect(), timeout=10)
    assert all(
        topic.startswith("dt/telemetry-lab/vehicle/") and topic.endswith("/telemetry") for topic in received
    )
