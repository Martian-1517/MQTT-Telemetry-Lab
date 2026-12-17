from __future__ import annotations

import random
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from telemetry_sim.api.app import create_app
from telemetry_sim.builder import CompiledSchema
from telemetry_sim.generators import DeviceContext, TickContext, build_generator, parse_spec
from telemetry_sim.registry import ScenarioRegistry, SchemaRegistry
from telemetry_sim.runs import RunManager
from telemetry_sim.schema import DomainSchema
from telemetry_sim.settings import Settings

ROOT = Path(__file__).resolve().parents[1]
T0 = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        schemas_dir=ROOT / "schemas",
        scenarios_dir=ROOT / "scenarios",
        output_dir=tmp_path / "output",
        data_dir=tmp_path / "data",
    )


@pytest.fixture(scope="session")
def schema_registry() -> SchemaRegistry:
    return SchemaRegistry(ROOT / "schemas").load()


@pytest.fixture
def manager(settings: Settings, schema_registry: SchemaRegistry) -> RunManager:
    return RunManager(
        settings, schema_registry, ScenarioRegistry(settings.scenarios_dir).load(schema_registry)
    )


@pytest.fixture
async def client(settings: Settings) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as http:
            yield http


def device(profile: dict[str, Any] | None = None, seed: str = "test") -> DeviceContext:
    return DeviceContext(index=0, device_id="dev-1", profile=profile or {}, rng=random.Random(seed))


def generate(spec: dict[str, Any], count: int = 5, profile: dict[str, Any] | None = None) -> list[Any]:
    """Drive one generator for ``count`` payloads and return the rendered values."""
    generator = build_generator(parse_spec(spec), device(profile))
    values = []
    for n in range(count):
        tick = TickContext(n=n, seq=n + 1, dt=1.0, t=float(n), now=T0, values={}, prev=None, scope={})
        values.append(generator.render(generator.next(tick)))
    return values


def tiny_schema(payload: dict[str, Any], **extra: Any) -> DomainSchema:
    return DomainSchema.model_validate(
        {"domain": "tiny", "title": "Tiny test schema", "payload": payload, **extra}
    )


def compile_tiny(
    payload: dict[str, Any], overrides: dict[str, Any] | None = None, **extra: Any
) -> CompiledSchema:
    return CompiledSchema(tiny_schema(payload, **extra), overrides=overrides)
