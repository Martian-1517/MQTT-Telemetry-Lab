"""Owns all simulation runs: validation, limits, start/stop and previews."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import secrets
from collections import OrderedDict
from typing import Any

from telemetry_sim.builder import CompiledSchema, SchemaError
from telemetry_sim.engine import RunStatus, SimulationRun
from telemetry_sim.models import MemorySinkConfig, RunConfig
from telemetry_sim.registry import NotFoundError, Scenario, ScenarioRegistry, SchemaRegistry
from telemetry_sim.settings import Settings
from telemetry_sim.sinks import MemorySink, build_sink
from telemetry_sim.utils import new_run_id

log = logging.getLogger("telemetry_sim.runs")

PREVIEW_MAX_PAYLOADS = 500


class LimitExceededError(ValueError):
    """The request exceeds a configured safety limit (devices, payloads, active runs)."""


class RunManager:
    def __init__(self, settings: Settings, schemas: SchemaRegistry, scenarios: ScenarioRegistry) -> None:
        self.settings = settings
        self.schemas = schemas
        self.scenarios = scenarios
        self._runs: OrderedDict[str, SimulationRun] = OrderedDict()

    # ----------------------------------------------------------------- create
    def _load_profiles(self, config: RunConfig) -> list[dict[str, Any]] | None:
        if config.profiles is not None:
            return config.profiles
        if config.profiles_file is None:
            return None
        path = self.settings.profiles_dir / config.profiles_file
        if not path.is_file():
            raise NotFoundError(
                f"profiles file {config.profiles_file!r} not found in {self.settings.profiles_dir}"
            )
        data = json.loads(path.read_text(encoding="utf-8"))
        profiles = data.get("profiles") if isinstance(data, dict) else data
        if not isinstance(profiles, list) or not profiles or not all(isinstance(p, dict) for p in profiles):
            raise SchemaError(
                f"profiles file {config.profiles_file!r} must contain a non-empty list of objects"
            )
        return profiles

    def _check_limits(self, config: RunConfig, *, preview: bool = False) -> None:
        s = self.settings
        if config.devices > s.max_devices:
            raise LimitExceededError(f"devices={config.devices} exceeds SIM_MAX_DEVICES={s.max_devices}")
        if config.total_payloads > s.max_payloads_per_run:
            raise LimitExceededError(
                f"devices x limit = {config.total_payloads} exceeds "
                f"SIM_MAX_PAYLOADS_PER_RUN={s.max_payloads_per_run}"
            )
        if preview and config.total_payloads > PREVIEW_MAX_PAYLOADS:
            raise LimitExceededError(
                f"previews are capped at {PREVIEW_MAX_PAYLOADS} payloads (devices x limit)"
            )
        if not preview and len(self.active()) >= s.max_active_runs:
            raise LimitExceededError(f"{s.max_active_runs} runs are already active (SIM_MAX_ACTIVE_RUNS)")

    def create(
        self, config: RunConfig, scenario: Scenario | None = None, *, preview: bool = False
    ) -> SimulationRun:
        self._check_limits(config, preview=preview)
        schema = self.schemas.get(config.domain)
        compiled = CompiledSchema(
            schema,
            overrides=config.overrides,
            profiles=self._load_profiles(config),
            alert_overrides=config.alert_overrides,
            extra_alerts=config.extra_alerts,
        )
        seed = config.seed if config.seed is not None else secrets.randbelow(2**31)
        sinks = [build_sink(sink) for sink in config.sinks]
        run_id = f"preview-{secrets.token_hex(4)}" if preview else new_run_id(config.domain)
        return SimulationRun(
            run_id=run_id,
            config=config,
            compiled=compiled,
            sinks=sinks,
            settings=self.settings,
            seed=seed,
            scenario=scenario,
        )

    async def start(self, config: RunConfig, scenario: Scenario | None = None) -> SimulationRun:
        run = self.create(config, scenario)
        run.task = asyncio.create_task(run.execute(), name=f"run:{run.run_id}")
        self._runs[run.run_id] = run
        self._prune()
        log.info(
            "started run %s (%s: %d devices x %d payloads, period %.3fs, seed %d)",
            run.run_id,
            config.domain,
            config.devices,
            config.limit,
            config.period,
            run.seed,
        )
        return run

    async def start_scenario(self, name: str, patch: dict[str, Any] | None = None) -> SimulationRun:
        scenario = self.scenarios.get(name)
        return await self.start(scenario.to_run_config(patch), scenario)

    async def preview(self, config: RunConfig) -> dict[str, Any]:
        """Generate payloads instantly (no pacing, no files) and return them with the alerts."""
        config = config.model_copy(
            update={"period": 0.0, "ramp_up": 0.0, "sinks": [MemorySinkConfig()], "save_artifacts": False}
        )
        run = self.create(config, preview=True)
        await run.execute()
        if run.status == RunStatus.FAILED:
            raise SchemaError(run.error or "preview failed")
        memory = next(sink for sink in run.sinks if isinstance(sink, MemorySink))
        return {
            "domain": config.domain,
            "seed": run.seed,
            "tick_s": run.tick,
            "stats": run.stats.to_dict(),
            "payloads": [emission.envelope() for emission in memory.emissions],
            "expected_alerts": [alert.to_dict() for alert in run.expected_alerts],
        }

    # ---------------------------------------------------------------- queries
    def get(self, run_id: str) -> SimulationRun:
        try:
            return self._runs[run_id]
        except KeyError:
            raise NotFoundError(f"unknown run {run_id!r}") from None

    def all(self) -> list[SimulationRun]:
        return list(reversed(self._runs.values()))

    def active(self) -> list[SimulationRun]:
        return [run for run in self._runs.values() if not run.status.finished]

    async def stop(self, run_id: str, *, timeout: float = 10.0) -> SimulationRun:
        run = self.get(run_id)
        if not run.status.finished:
            run.request_stop()
            if not await run.wait(timeout) and run.task is not None:
                run.task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await run.task
        return run

    async def shutdown(self) -> None:
        for run in self.active():
            run.request_stop()
        tasks = [run.task for run in self._runs.values() if run.task is not None and not run.task.done()]
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=10)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

    def _prune(self) -> None:
        finished = [rid for rid, run in self._runs.items() if run.status.finished]
        while len(self._runs) > self.settings.max_runs_retained and finished:
            self._runs.pop(finished.pop(0), None)
