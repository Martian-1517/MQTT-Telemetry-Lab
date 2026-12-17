"""Sink factory."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from telemetry_sim.sinks.base import Sink, SinkContext, SinkError
from telemetry_sim.sinks.console import ConsoleSink
from telemetry_sim.sinks.files import CsvSink, JsonlSink
from telemetry_sim.sinks.network import MqttSink, WebhookSink

if TYPE_CHECKING:
    from telemetry_sim.alerts import ExpectedAlert
    from telemetry_sim.events import Emission
    from telemetry_sim.models import MemorySinkConfig


class MemorySink(Sink):
    """Keeps payloads and alerts in memory - used by previews and tests."""

    name = "memory"

    def __init__(self, config: MemorySinkConfig | None = None) -> None:
        self.max_items = config.max_items if config else 10_000
        self.emissions: list[Emission] = []
        self.alerts: list[ExpectedAlert] = []

    async def write(self, emission: Emission) -> None:
        if len(self.emissions) < self.max_items:
            self.emissions.append(emission)

    async def write_alert(self, alert: ExpectedAlert) -> None:
        if len(self.alerts) < self.max_items:
            self.alerts.append(alert)

    @property
    def payloads(self) -> list[dict[str, Any]]:
        return [emission.payload for emission in self.emissions]

    def describe(self) -> dict[str, Any]:
        return {"type": self.name, "items": len(self.emissions)}


def build_sink(config: Any) -> Sink:
    builders = {
        "console": ConsoleSink,
        "csv": CsvSink,
        "jsonl": JsonlSink,
        "webhook": WebhookSink,
        "mqtt": MqttSink,
        "memory": MemorySink,
    }
    return builders[config.type](config)


__all__ = [
    "ConsoleSink",
    "CsvSink",
    "JsonlSink",
    "MemorySink",
    "MqttSink",
    "Sink",
    "SinkContext",
    "SinkError",
    "WebhookSink",
    "build_sink",
]
