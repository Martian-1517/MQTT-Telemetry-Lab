"""Shared helpers for API routes."""

from __future__ import annotations

from typing import Any

from fastapi import Request, WebSocket

from telemetry_sim.registry import ScenarioRegistry, SchemaRegistry
from telemetry_sim.runs import RunManager
from telemetry_sim.settings import Settings


def manager(request: Request) -> RunManager:
    return request.app.state.manager


def ws_manager(websocket: WebSocket) -> RunManager:
    return websocket.app.state.manager


def schemas(request: Request) -> SchemaRegistry:
    return request.app.state.manager.schemas


def scenarios(request: Request) -> ScenarioRegistry:
    return request.app.state.manager.scenarios


def settings(request: Request) -> Settings:
    return request.app.state.manager.settings


def run_links(request: Request, run_id: str) -> dict[str, Any]:
    base = str(request.base_url).rstrip("/")
    ws_base = "ws" + base[4:] if base.startswith("http") else base
    api = f"{base}/api/v1/runs/{run_id}"
    return {
        "self": api,
        "alerts": f"{api}/alerts",
        "payloads": f"{api}/payloads",
        "verify": f"{api}/verify",
        "stop": f"{api}/stop",
        "files": f"{api}/files",
        "stream": f"{ws_base}/api/v1/runs/{run_id}/stream",
        "dashboard": f"{base}/dashboard?run={run_id}",
    }
