"""FastAPI application factory."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from importlib import resources

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import ValidationError

from telemetry_sim import __version__
from telemetry_sim.api.routes import opendata, runs, scenarios, schemas, system
from telemetry_sim.builder import SchemaError
from telemetry_sim.expressions import ExpressionError
from telemetry_sim.generators import GeneratorSpecError, format_validation_error
from telemetry_sim.opendata.opensky import OpenSkyError
from telemetry_sim.registry import ConflictError, NotFoundError, ScenarioRegistry, SchemaRegistry
from telemetry_sim.runs import LimitExceededError, RunManager
from telemetry_sim.settings import Settings, get_settings

log = logging.getLogger("telemetry_sim.api")

DESCRIPTION = """
**MQTT Telemetry Lab** generates standards-based IoT payloads (vehicle, flight, bank, school,
construction, healthcare, energy, cold chain) with configurable field behaviours
(`inc` / `dec` / `stale` / `walk` / `random` / `sine`), and records the alerts a correct
application **should** raise - so you can verify your alerting before real devices exist.

Typical flow: `GET /api/v1/schemas` -> `POST /api/v1/runs` -> `GET /api/v1/runs/{id}/alerts`
-> `POST /api/v1/runs/{id}/verify`. Import `postman/` into Postman for ready-made requests.
"""

TAGS = [
    {"name": "system", "description": "Health and capabilities."},
    {"name": "schemas", "description": "Standards-based domain schemas: browse, sample, contract, register."},
    {"name": "runs", "description": "Start, monitor, stop and verify simulation runs."},
    {"name": "scenarios", "description": "Ready-made, reproducible test scenarios with expected alerts."},
    {"name": "open data", "description": "Seed simulations from live open data (OpenSky Network)."},
]


def _error(status: int, detail: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"detail": detail})


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        schema_registry = SchemaRegistry(settings.schemas_dir).load()
        scenario_registry = ScenarioRegistry(settings.scenarios_dir).load(schema_registry)
        app.state.manager = RunManager(settings, schema_registry, scenario_registry)
        log.info(
            "simulator ready: %d schemas, %d scenarios, output -> %s",
            len(schema_registry.domains()),
            len(scenario_registry.names()),
            settings.output_dir,
        )
        yield
        await app.state.manager.shutdown()

    app = FastAPI(
        title="MQTT Telemetry Lab - Telemetry Simulator",
        version=__version__,
        description=DESCRIPTION,
        openapi_tags=TAGS,
        lifespan=lifespan,
    )

    @app.exception_handler(NotFoundError)
    async def _not_found(_: Request, exc: NotFoundError) -> JSONResponse:
        return _error(404, str(exc))

    @app.exception_handler(ConflictError)
    async def _conflict(_: Request, exc: ConflictError) -> JSONResponse:
        return _error(409, str(exc))

    @app.exception_handler(LimitExceededError)
    async def _limit(_: Request, exc: LimitExceededError) -> JSONResponse:
        return _error(422, str(exc))

    @app.exception_handler(SchemaError)
    @app.exception_handler(GeneratorSpecError)
    @app.exception_handler(ExpressionError)
    async def _invalid(_: Request, exc: ValueError) -> JSONResponse:
        return _error(422, str(exc))

    @app.exception_handler(ValidationError)
    async def _validation(_: Request, exc: ValidationError) -> JSONResponse:
        return _error(422, format_validation_error(exc))

    @app.exception_handler(OpenSkyError)
    async def _opensky(_: Request, exc: OpenSkyError) -> JSONResponse:
        return _error(502, str(exc))

    @app.get("/", include_in_schema=False)
    async def index() -> RedirectResponse:
        return RedirectResponse("/dashboard")

    @app.get("/dashboard", include_in_schema=False)
    async def dashboard() -> HTMLResponse:
        html = (
            resources.files("telemetry_sim.api").joinpath("static/dashboard.html").read_text(encoding="utf-8")
        )
        return HTMLResponse(html)

    for router in (system.router, schemas.router, runs.router, scenarios.router, opendata.router):
        app.include_router(router)
    return app
