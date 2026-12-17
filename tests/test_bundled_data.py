"""Bundled data is part of the product: every schema and scenario must keep working."""

from __future__ import annotations

import pytest

from conftest import ROOT
from telemetry_sim.builder import CompiledSchema
from telemetry_sim.contract import build_contract
from telemetry_sim.models import RunConfig
from telemetry_sim.registry import ScenarioRegistry, SchemaRegistry

SCENARIOS = sorted(p.stem for p in (ROOT / "scenarios").glob("*.json"))
DOMAINS = sorted(p.stem for p in (ROOT / "schemas").glob("*.json"))


def test_bundled_files_load_without_errors(schema_registry):
    assert schema_registry.errors == {}
    assert schema_registry.domains() == DOMAINS
    scenarios = ScenarioRegistry(ROOT / "scenarios").load(schema_registry)
    assert scenarios.errors == {} and scenarios.names() == SCENARIOS
    custom = SchemaRegistry(ROOT / "examples" / "custom_schema").load()
    assert custom.errors == {} and custom.domains() == ["greenhouse"]


@pytest.mark.parametrize("name", SCENARIOS)
async def test_scenario_expectations_hold(manager, name):
    patch = {"period": 0, "sinks": ["memory"], "save_artifacts": False}
    run = await manager.start_scenario(name, patch)
    await run.wait(60)
    assert run.status.value == "completed", run.error
    assert run.scenario_check["passed"], run.scenario_check


@pytest.mark.parametrize("domain", ["vehicle", "flight", "healthcare", "energy", "cold_chain"])
async def test_healthy_devices_raise_no_alerts(manager, domain):
    """Baselines must be quiet so that every alert in a scenario is caused by the scenario."""
    result = await manager.preview(RunConfig(domain=domain, devices=5, limit=100, seed=3))
    assert result["expected_alerts"] == []


@pytest.mark.parametrize("domain", DOMAINS)
async def test_contract_describes_the_payloads(manager, schema_registry, domain):
    preview = await manager.preview(RunConfig(domain=domain, devices=2, limit=5, seed=1))
    payloads = [item["payload"] for item in preview["payloads"]]
    contract = build_contract(CompiledSchema(schema_registry.get(domain)), payloads)
    assert contract["$schema"].endswith("2020-12/schema")
    assert set(contract["required"]) == set(payloads[0])
    numeric = {"number", "integer"}
    for key, value in payloads[0].items():
        prop = contract["properties"][key]
        if isinstance(value, float) and "type" in prop:
            assert prop["type"] in numeric or "number" in prop["type"], (key, prop)
