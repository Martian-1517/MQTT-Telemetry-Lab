"""Sink interface: where generated payloads (and expected alerts) go."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from telemetry_sim.alerts import ExpectedAlert
    from telemetry_sim.events import Emission
    from telemetry_sim.models import RunConfig
    from telemetry_sim.settings import Settings


class SinkError(RuntimeError):
    """A sink could not be opened (e.g. MQTT broker unreachable)."""


@dataclass(slots=True)
class SinkContext:
    run_id: str
    domain: str
    title: str
    output_dir: Path
    topic_template: str
    seed: int
    config: RunConfig
    settings: Settings
    signal_aliases: dict[str, str] = field(default_factory=dict)


class Sink(ABC):
    name: str = "sink"

    async def open(self, ctx: SinkContext) -> None:  # noqa: B027 - optional hook
        """Prepare resources (files, connections)."""

    @abstractmethod
    async def write(self, emission: Emission) -> None:
        """Deliver one payload."""

    async def write_alert(self, alert: ExpectedAlert) -> None:  # noqa: B027 - optional hook
        """Record an expected alert (the *oracle*). Delivery sinks ignore these on purpose:
        sending the answers to the application under test would defeat the test."""

    async def close(self, summary: dict[str, Any] | None = None) -> None:  # noqa: B027 - optional hook
        """Flush and release resources."""

    def describe(self) -> dict[str, Any]:
        return {"type": self.name}

    def files(self) -> list[Path]:
        return []
