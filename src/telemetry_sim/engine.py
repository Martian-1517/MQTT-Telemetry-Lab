"""The asyncio simulation engine.

One task per simulated device produces payloads at ``period`` intervals (scheduled against a
monotonic clock, so pacing does not drift), applies timeline events and chaos, records the
expected alerts and pushes everything onto a bounded queue. A single dispatcher task drains
the queue into the sinks, which gives natural back-pressure when a sink (e.g. a slow
webhook) cannot keep up.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
import time
from collections import Counter, deque
from dataclasses import dataclass, field, replace
from datetime import UTC, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from telemetry_sim.alerts import AlertEvaluator, ExpectedAlert
from telemetry_sim.builder import CompiledSchema, DeviceBuilder, Patch, SchemaError
from telemetry_sim.chaos import ChaosMonkey
from telemetry_sim.events import Emission
from telemetry_sim.generators import DeviceContext, GeneratorSpecError
from telemetry_sim.sinks import Sink, SinkContext
from telemetry_sim.utils import dumps, get_path, isoformat_z, utcnow

if TYPE_CHECKING:
    from telemetry_sim.models import RunConfig
    from telemetry_sim.registry import Scenario
    from telemetry_sim.settings import Settings

log = logging.getLogger("telemetry_sim.engine")

QUEUE_SIZE = 10_000
SUBSCRIBER_QUEUE_SIZE = 1_000
YIELD_EVERY = 64
_END = object()
_SECRET_KEYS = frozenset({"password", "authorization", "x-api-key", "api_key", "token"})


class RunStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    FAILED = "failed"

    @property
    def finished(self) -> bool:
        return self in (RunStatus.COMPLETED, RunStatus.CANCELLED, RunStatus.FAILED)


@dataclass
class RunStats:
    generated: int = 0
    emitted: int = 0
    dropped: int = 0
    duplicated: int = 0
    reordered: int = 0
    nulled: int = 0
    spiked: int = 0
    alerts: int = 0
    stream_dropped: int = 0
    alerts_by_rule: Counter[str] = field(default_factory=Counter)
    alerts_by_severity: Counter[str] = field(default_factory=Counter)
    sink_errors: Counter[str] = field(default_factory=Counter)

    def to_dict(self) -> dict[str, Any]:
        return {
            "generated": self.generated,
            "emitted": self.emitted,
            "dropped": self.dropped,
            "duplicated": self.duplicated,
            "reordered": self.reordered,
            "nulled": self.nulled,
            "spiked": self.spiked,
            "alerts": self.alerts,
            "stream_dropped": self.stream_dropped,
            "alerts_by_rule": dict(sorted(self.alerts_by_rule.items())),
            "alerts_by_severity": dict(sorted(self.alerts_by_severity.items())),
            "sink_errors": dict(self.sink_errors),
        }


@dataclass(slots=True)
class DeviceRuntime:
    index: int
    device_id: str
    builder: DeviceBuilder
    evaluator: AlertEvaluator
    chaos: ChaosMonkey | None
    pace_rng: random.Random
    timeline: dict[int, list[Patch]]


def _first_error(exc: BaseException) -> BaseException:
    while isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        exc = exc.exceptions[0]
    return exc


def mask_secrets(value: Any) -> Any:
    """Hide passwords / auth headers before a config is written to disk or returned."""
    if isinstance(value, dict):
        return {
            key: ("***" if str(key).lower() in _SECRET_KEYS and item else mask_secrets(item))
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [mask_secrets(item) for item in value]
    return value


class SimulationRun:
    def __init__(
        self,
        *,
        run_id: str,
        config: RunConfig,
        compiled: CompiledSchema,
        sinks: list[Sink],
        settings: Settings,
        seed: int,
        scenario: Scenario | None = None,
    ) -> None:
        self.run_id = run_id
        self.config = config
        self.compiled = compiled
        self.schema = compiled.schema
        self.sinks = sinks
        self.settings = settings
        self.seed = seed
        self.scenario = scenario
        self.status = RunStatus.PENDING
        self.error: str | None = None
        self.stats = RunStats()
        self.expected_alerts: list[ExpectedAlert] = []
        self.recent: deque[Emission] = deque(maxlen=settings.recent_payloads_buffer)
        self.created_at = utcnow()
        self.started_at = None
        self.finished_at = None
        self.elapsed_s: float | None = None
        self.output_dir = settings.output_dir / run_id
        self.tick = config.tick or (config.period if config.period > 0 else self.schema.default_tick)
        start = config.start_time or self.created_at
        self.start_time = start.replace(tzinfo=UTC) if start.tzinfo is None else start.astimezone(UTC)
        self.scenario_check: dict[str, Any] | None = None
        self.task: asyncio.Task[None] | None = None
        self._stop = asyncio.Event()
        self._done = asyncio.Event()
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self._t0 = 0.0
        self.devices = self._create_devices()

    # ------------------------------------------------------------------ set-up
    def _create_devices(self) -> list[DeviceRuntime]:
        cfg, compiled = self.config, self.compiled
        patches = [(event, compiled.build_patch(event.field, event.set)) for event in cfg.timeline]
        chaos_paths = self._chaos_paths() if cfg.chaos.enabled else []
        devices: list[DeviceRuntime] = []
        seen: set[str] = set()
        for index in range(cfg.devices):
            rng = random.Random(f"{self.seed}:{index}")
            profile = compiled.profile_for(index)
            device_id = compiled.make_device_id(index, rng, profile)
            if device_id in seen:  # more devices than profiles: keep ids unique
                device_id = f"{device_id}-{index + 1}"
            seen.add(device_id)
            context = DeviceContext(
                index=index,
                device_id=device_id,
                profile=profile,
                rng=rng,
                run_id=self.run_id,
                domain=self.schema.domain,
                locale=self.schema.locale,
            )
            try:
                builder = DeviceBuilder(compiled, context)
                evaluator = AlertEvaluator(compiled.compiled_rules, context, self.run_id)
            except GeneratorSpecError as exc:
                raise SchemaError(f"device {index} ({device_id}): {exc}") from None
            timeline: dict[int, list[Patch]] = {}
            for event, patch in patches:
                if event.devices is None or index in event.devices:
                    timeline.setdefault(event.at, []).append(patch)
            chaos = (
                ChaosMonkey(cfg.chaos, random.Random(f"{self.seed}:{index}:chaos"), chaos_paths)
                if cfg.chaos.enabled
                else None
            )
            devices.append(
                DeviceRuntime(
                    index=index,
                    device_id=device_id,
                    builder=builder,
                    evaluator=evaluator,
                    chaos=chaos,
                    pace_rng=random.Random(f"{self.seed}:{index}:pace"),
                    timeline=timeline,
                )
            )
        return devices

    def _console_signals(self) -> dict[str, str]:
        """Aliases for console summaries - fields targeted by overrides/timeline come first."""
        aliases = self.compiled.alias_paths
        by_path = {path: alias for alias, path in aliases.items()}
        focus: list[str] = []
        for target in [*self.config.overrides, *(event.field for event in self.config.timeline)]:
            alias = target if target in aliases else by_path.get(target)
            if alias and alias not in focus:
                focus.append(alias)
        signals = self.compiled.signal_aliases
        return {alias: aliases[alias] for alias in focus} | {
            alias: path for alias, path in signals.items() if alias not in focus
        }

    def _chaos_paths(self) -> list[str]:
        fields = self.config.chaos.fields
        if not fields:
            return self.compiled.measurement_paths
        paths = []
        for target in fields:
            kind, key = self.compiled.resolve_target(target)
            if kind != "node":
                raise SchemaError(f"chaos field {target!r} is a variable, not a payload field")
            paths.append(key)
        return paths

    # --------------------------------------------------------------- lifecycle
    @property
    def total_payloads(self) -> int:
        return self.config.total_payloads

    def request_stop(self) -> None:
        self._stop.set()

    async def wait(self, timeout: float | None = None) -> bool:
        try:
            await asyncio.wait_for(self._done.wait(), timeout=timeout)
        except TimeoutError:
            return False
        return True

    async def execute(self) -> None:
        self.status = RunStatus.RUNNING
        self.started_at = utcnow()
        self._t0 = time.perf_counter()
        opened: list[Sink] = []
        try:
            context = SinkContext(
                run_id=self.run_id,
                domain=self.schema.domain,
                title=self.schema.title,
                output_dir=self.output_dir,
                topic_template=self.schema.topic,
                seed=self.seed,
                config=self.config,
                settings=self.settings,
                signal_aliases=self._console_signals(),
            )
            for sink in self.sinks:
                await sink.open(context)
                opened.append(sink)
            await self._run_devices()
            self.status = RunStatus.CANCELLED if self._stop.is_set() else RunStatus.COMPLETED
        except asyncio.CancelledError:
            self.status = RunStatus.CANCELLED
            raise
        except Exception as exc:  # noqa: BLE001 - a failed run is reported, never crashes the server
            error = _first_error(exc)
            self.status = RunStatus.FAILED
            self.error = f"{type(error).__name__}: {error}"
            log.error("run %s failed: %s", self.run_id, self.error)
        finally:
            await self._finalize(opened)

    async def _run_devices(self) -> None:
        queue: asyncio.Queue[Any] = asyncio.Queue(maxsize=QUEUE_SIZE)
        dispatcher = asyncio.create_task(self._dispatch(queue), name=f"{self.run_id}:dispatch")
        try:
            async with asyncio.TaskGroup() as group:
                for device in self.devices:
                    group.create_task(
                        self._device_loop(device, queue), name=f"{self.run_id}:{device.device_id}"
                    )
        except BaseException:
            dispatcher.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await dispatcher
            raise
        await queue.put(_END)
        await dispatcher

    async def _finalize(self, opened: list[Sink]) -> None:
        self.finished_at = utcnow()
        self.elapsed_s = round(time.perf_counter() - self._t0, 3)
        self.expected_alerts.sort(key=lambda a: (a.seq, a.device_index, a.rule_id))
        if self.scenario is not None and self.status == RunStatus.COMPLETED:
            from telemetry_sim.registry import check_scenario

            self.scenario_check = check_scenario(self.scenario, self.expected_alerts)
        summary = self.summary()
        for sink in opened:
            try:
                await sink.close(summary)
            except Exception as exc:  # noqa: BLE001
                log.warning("closing sink %s failed: %s", sink.name, exc)
        if self.config.save_artifacts:
            try:
                self._write_artifacts()
            except OSError as exc:
                log.error("could not write artifacts for %s: %s", self.run_id, exc)
        self._broadcast({"type": "end", "run": self.summary()})
        self._done.set()

    async def _sleep(self, delay: float) -> bool:
        """Sleep, but wake up immediately when a stop is requested. Returns True if stopping."""
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=delay)
        except TimeoutError:
            return False
        return True

    # ------------------------------------------------------------- production
    async def _device_loop(self, device: DeviceRuntime, queue: asyncio.Queue[Any]) -> None:
        cfg = self.config
        loop = asyncio.get_running_loop()
        stagger = cfg.ramp_up * device.index / (len(self.devices) - 1) if len(self.devices) > 1 else 0.0
        if stagger and await self._sleep(stagger):
            return
        t0 = loop.time()
        held: list[Emission] = []
        for n in range(cfg.limit):
            if self._stop.is_set():
                break
            seq = n + 1
            for patch in device.timeline.get(seq, ()):
                device.builder.apply(patch)
            now = self.start_time + timedelta(seconds=n * self.tick) if cfg.clock == "simulated" else utcnow()
            payload, _ = device.builder.build(n=n, seq=seq, dt=self.tick, t=n * self.tick, now=now)
            self.stats.generated += 1
            await self._deliver(device, payload, seq, isoformat_z(now, milliseconds=True), queue, held)
            if cfg.period > 0 and seq < cfg.limit:
                target = t0 + seq * cfg.period
                if cfg.jitter:
                    target += device.pace_rng.uniform(-cfg.jitter, cfg.jitter) * cfg.period
                delay = target - loop.time()
                if delay > 0 and await self._sleep(delay):
                    break
            elif seq % YIELD_EVERY == 0:
                await asyncio.sleep(0)  # keep the API responsive during burst runs
        for emission in held:
            await queue.put(emission)

    async def _deliver(
        self,
        device: DeviceRuntime,
        payload: dict[str, Any],
        seq: int,
        timestamp: str,
        queue: asyncio.Queue[Any],
        held: list[Emission],
    ) -> None:
        decision = device.chaos.decide(payload) if device.chaos else None
        if decision is not None and decision.drop:
            self.stats.dropped += 1
            return
        flags = tuple(f for f in decision.flags if f not in ("duplicate", "out_of_order")) if decision else ()
        for flag in flags:
            if flag.startswith("null:"):
                self.stats.nulled += 1
            elif flag.startswith("spike:"):
                self.stats.spiked += 1
        message_field = self.schema.message_id_field
        message_id = get_path(payload, message_field, None) if message_field else None
        alerts = device.evaluator.evaluate(
            payload, seq=seq, timestamp=timestamp, message_id=None if message_id is None else str(message_id)
        )
        for alert in alerts:
            self.expected_alerts.append(alert)
            self.stats.alerts += 1
            self.stats.alerts_by_rule[alert.rule_id] += 1
            self.stats.alerts_by_severity[alert.severity] += 1
        emission = Emission(
            run_id=self.run_id,
            device_id=device.device_id,
            device_index=device.index,
            seq=seq,
            timestamp=timestamp,
            payload=payload,
            chaos=flags,
        )
        batch = [emission]
        if decision is not None and decision.duplicate:
            batch.append(replace(emission, chaos=flags + ("duplicate",), duplicate=True))
            self.stats.duplicated += 1
        if decision is not None and decision.hold and not held:
            held.extend(replace(item, chaos=item.chaos + ("out_of_order",)) for item in batch)
            self.stats.reordered += 1
            batch = []
        elif held:
            batch.extend(held)
            held.clear()
        for item in batch:
            await queue.put(item)
        for alert in alerts:
            await queue.put(alert)

    # -------------------------------------------------------------- delivery
    async def _dispatch(self, queue: asyncio.Queue[Any]) -> None:
        while True:
            item = await queue.get()
            if item is _END:
                return
            if isinstance(item, ExpectedAlert):
                for sink in self.sinks:
                    await self._safe_call(sink, sink.write_alert, item)
                self._broadcast({"type": "alert", "alert": item.to_dict()})
                continue
            self.stats.emitted += 1
            self.recent.append(item)
            for sink in self.sinks:
                await self._safe_call(sink, sink.write, item)
            if self._subscribers:
                self._broadcast({"type": "payload", **item.envelope()})

    async def _safe_call(self, sink: Sink, method: Any, item: Any) -> None:
        try:
            await method(item)
        except Exception as exc:  # noqa: BLE001 - one failing sink must not stop the others
            self.stats.sink_errors[sink.name] += 1
            if self.stats.sink_errors[sink.name] <= 3:
                log.warning("sink %s failed in run %s: %s", sink.name, self.run_id, exc)

    # -------------------------------------------------------------- streaming
    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=SUBSCRIBER_QUEUE_SIZE)
        if self.status.finished:
            queue.put_nowait({"type": "end", "run": self.summary()})
        else:
            self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        self._subscribers.discard(queue)

    def _broadcast(self, message: dict[str, Any]) -> None:
        for queue in list(self._subscribers):
            try:
                queue.put_nowait(message)
            except asyncio.QueueFull:
                self.stats.stream_dropped += 1
        if message.get("type") == "end":
            self._subscribers.clear()

    # --------------------------------------------------------------- reports
    def files(self) -> list[str]:
        paths = [path for sink in self.sinks for path in sink.files()]
        if self.config.save_artifacts:
            paths += [self.output_dir / "manifest.json", self.output_dir / "expected_alerts.jsonl"]
        return [path.name for path in paths]

    def summary(self) -> dict[str, Any]:
        elapsed = self.elapsed_s
        if elapsed is None and self.status == RunStatus.RUNNING:
            elapsed = round(time.perf_counter() - self._t0, 3)
        total = self.total_payloads
        return {
            "run_id": self.run_id,
            "name": self.config.name,
            "status": self.status.value,
            "domain": self.schema.domain,
            "title": self.schema.title,
            "devices": self.config.devices,
            "limit": self.config.limit,
            "period": self.config.period,
            "total_payloads": total,
            "progress": round(self.stats.generated / total, 4) if total else 1.0,
            "seed": self.seed,
            "clock": self.config.clock,
            "tick_s": self.tick,
            "created_at": isoformat_z(self.created_at),
            "started_at": isoformat_z(self.started_at) if self.started_at else None,
            "finished_at": isoformat_z(self.finished_at) if self.finished_at else None,
            "elapsed_s": elapsed,
            "throughput_per_s": round(self.stats.emitted / elapsed, 1) if elapsed else None,
            "stats": self.stats.to_dict(),
            "sinks": [sink.describe() for sink in self.sinks],
            "files": self.files(),
            "error": self.error,
            "scenario": self.scenario.name if self.scenario else None,
            "scenario_check": self.scenario_check,
        }

    def manifest(self) -> dict[str, Any]:
        return {
            **self.summary(),
            "schema": {
                "domain": self.schema.domain,
                "version": self.schema.version,
                "standards": [s.model_dump(exclude_none=True) for s in self.schema.standards],
            },
            "config": mask_secrets(self.config.model_dump(mode="json", exclude_none=True)),
            "replay_hint": "POST this 'config' (with the same seed) to /api/v1/runs to reproduce the data.",
        }

    def _write_artifacts(self) -> None:
        self.output_dir.mkdir(parents=True, exist_ok=True)
        with (self.output_dir / "expected_alerts.jsonl").open("w", encoding="utf-8") as handle:
            for alert in self.expected_alerts:
                handle.write(dumps(alert.to_dict()) + "\n")
        (self.output_dir / "manifest.json").write_text(
            dumps(self.manifest(), pretty=True) + "\n", encoding="utf-8"
        )
