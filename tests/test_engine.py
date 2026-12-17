from __future__ import annotations

import asyncio
import json

import pytest

from telemetry_sim.engine import RunStatus
from telemetry_sim.models import RunConfig
from telemetry_sim.sinks import MemorySink

START = "2026-01-01T00:00:00Z"


def config(**kwargs):
    base = {
        "domain": "vehicle",
        "limit": 6,
        "devices": 2,
        "period": 0,
        "seed": 11,
        "start_time": START,
        "sinks": ["memory"],
    }
    return RunConfig.model_validate({**base, **kwargs})


async def execute(manager, **kwargs):
    run = manager.create(config(**kwargs))
    await run.execute()
    memory = next((s for s in run.sinks if isinstance(s, MemorySink)), None)
    return run, memory


async def test_limit_is_per_device(manager):
    run, memory = await execute(manager, devices=3, limit=7)
    assert run.status == RunStatus.COMPLETED
    assert run.stats.generated == 21 == len(memory.emissions)
    assert {e.device_id for e in memory.emissions} == {d.device_id for d in run.devices}


async def test_same_seed_same_data(manager):
    _, first = await execute(manager)
    _, again = await execute(manager)
    _, other = await execute(manager, seed=12)
    assert first.payloads == again.payloads
    assert first.payloads != other.payloads


async def test_chaos_changes_delivery_not_data(manager):
    _, clean = await execute(manager, limit=40)
    run, noisy = await execute(manager, limit=40, chaos={"drop_rate": 0.2, "duplicate_rate": 0.2})
    originals = {(e.device_id, e.seq): e.payload for e in clean.emissions}
    assert run.stats.dropped > 0 and run.stats.duplicated > 0
    assert len(noisy.emissions) == run.stats.generated - run.stats.dropped + run.stats.duplicated
    assert all(e.payload == originals[(e.device_id, e.seq)] for e in noisy.emissions)


async def test_out_of_order_delivery(manager):
    _, memory = await execute(manager, devices=1, limit=4, chaos={"out_of_order_rate": 1.0})
    assert [e.seq for e in memory.emissions] == [2, 1, 4, 3]


async def test_dropped_payloads_raise_no_expected_alerts(manager):
    overheat = {"coolant_temp": {"mode": "inc", "start": 120, "step": 1, "max": 200}}
    run, _ = await execute(manager, overrides=overheat)
    assert run.stats.alerts_by_rule["ENGINE_OVERHEAT"] == 2
    dropped, _ = await execute(manager, overrides=overheat, chaos={"drop_rate": 1.0})
    assert dropped.stats.emitted == 0 and dropped.expected_alerts == []


async def test_period_paces_payloads(manager):
    run, _ = await execute(manager, devices=1, limit=4, period=0.05)
    assert 0.14 <= run.elapsed_s < 1.5


async def test_stop_is_graceful(manager):
    run = await manager.start(config(limit=1000, period=0.5))
    await asyncio.sleep(0.2)
    await manager.stop(run.run_id)
    assert run.status == RunStatus.CANCELLED
    assert 0 < run.stats.generated < 2000
    assert (run.output_dir / "manifest.json").is_file()


async def test_runtime_errors_fail_the_run_with_a_reason(manager):
    timeline = [{"at": 3, "field": "speed", "set": {"$gen": "expr", "expr": "1 / 0"}}]
    run, _ = await execute(manager, timeline=timeline)
    assert run.status == RunStatus.FAILED
    assert "division by zero" in run.error


async def test_file_sinks_and_manifest(manager):
    sinks = [
        "csv",
        "jsonl",
        {
            "type": "webhook",
            "url": "http://127.0.0.1:9/never",
            "headers": {"Authorization": "Bearer s3cr3t"},
            "retries": 0,
            "concurrency": 20,
        },
    ]
    run, _ = await execute(
        manager, sinks=sinks, overrides={"coolant_temp": {"mode": "inc", "start": 120, "step": 1}}
    )
    out = run.output_dir
    header = (out / "payloads.csv").read_text(encoding="utf-8").splitlines()[0]
    assert header.startswith("_device_id,_seq,_timestamp,_chaos,messageId")
    assert "Vehicle.Powertrain.CombustionEngine.EngineCoolant.Temperature" in header
    assert len((out / "payloads.jsonl").read_text(encoding="utf-8").splitlines()) == 12
    assert len((out / "alerts.csv").read_text(encoding="utf-8").splitlines()) == 3  # header + 2 devices
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["seed"] == 11 and "s3cr3t" not in json.dumps(manifest)
    webhook = next(s for s in manifest["sinks"] if s["type"] == "webhook")
    assert webhook["failed"] == 12  # unreachable endpoint: recorded, but the run still completes
    assert manifest["status"] == "completed"


@pytest.mark.parametrize("field", ["profiles", "profiles_file"])
async def test_profiles_override(manager, settings, field):
    profiles = [
        {
            "icao24": "abc123",
            "callsign": "TEST1",
            "origin_country": "Testland",
            "latitude": 10.0,
            "longitude": 20.0,
            "baro_altitude": 9000.0,
            "velocity": 200.0,
            "true_track": 90.0,
            "squawk": "1200",
            "category": 4,
        }
    ]
    extra = {"profiles": profiles}
    if field == "profiles_file":
        settings.profiles_dir.mkdir(parents=True)
        (settings.profiles_dir / "mine.json").write_text(json.dumps({"profiles": profiles}), encoding="utf-8")
        extra = {"profiles_file": "mine.json"}
    run, memory = await execute(manager, domain="flight", devices=1, limit=2, **extra)
    assert memory.payloads[0]["icao24"] == "abc123" and memory.payloads[0]["callsign"] == "TEST1"
