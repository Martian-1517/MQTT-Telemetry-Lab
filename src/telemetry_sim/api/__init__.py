"""REST + WebSocket API (FastAPI) - drive the simulator from Postman, curl or CI."""

from telemetry_sim.api.app import create_app

__all__ = ["create_app"]
