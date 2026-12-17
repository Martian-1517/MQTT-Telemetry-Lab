"""Chaos injection: make the simulated network and sensors misbehave like real ones.

Real fleets drop messages, redeliver them (MQTT QoS 1 is *at least once*), deliver them out
of order, and report glitchy readings. A robust consumer must cope - chaos lets you prove
it does. Chaos uses its own RNG stream, so turning it on never changes the generated data
itself, only how it is delivered.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from telemetry_sim.utils import get_path, set_path, to_number


class ChaosConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    drop_rate: float = Field(
        default=0.0, ge=0.0, le=1.0, description="Payload is never delivered (packet loss)."
    )
    duplicate_rate: float = Field(default=0.0, ge=0.0, le=1.0, description="Payload is delivered twice.")
    out_of_order_rate: float = Field(
        default=0.0, ge=0.0, le=1.0, description="Payload is held back and delivered after the next one."
    )
    null_rate: float = Field(default=0.0, ge=0.0, le=1.0, description="A random sensor field becomes null.")
    spike_rate: float = Field(
        default=0.0, ge=0.0, le=1.0, description="A random numeric field gets an outlier."
    )
    spike_factor: float = Field(default=3.0, gt=0, description="Outlier = value * spike_factor.")
    fields: list[str] | None = Field(
        default=None, description="Restrict null/spike injection to these paths or aliases."
    )

    @property
    def enabled(self) -> bool:
        return any(
            (self.drop_rate, self.duplicate_rate, self.out_of_order_rate, self.null_rate, self.spike_rate)
        )


@dataclass(slots=True)
class ChaosDecision:
    drop: bool = False
    duplicate: bool = False
    hold: bool = False
    flags: list[str] = field(default_factory=list)


class ChaosMonkey:
    """Per-device chaos with its own deterministic RNG stream."""

    def __init__(self, config: ChaosConfig, rng: random.Random, eligible_paths: list[str]) -> None:
        self._config = config
        self._rng = rng
        self._paths = eligible_paths

    def decide(self, payload: dict[str, Any]) -> ChaosDecision:
        cfg, rng = self._config, self._rng
        decision = ChaosDecision()
        if cfg.drop_rate and rng.random() < cfg.drop_rate:
            decision.drop = True
            decision.flags.append("dropped")
            return decision
        if cfg.null_rate and self._paths and rng.random() < cfg.null_rate:
            path = rng.choice(self._paths)
            set_path(payload, path, None)
            decision.flags.append(f"null:{path}")
        if cfg.spike_rate and self._paths and rng.random() < cfg.spike_rate:
            numeric = [p for p in self._paths if _is_spikeable(get_path(payload, p, None))]
            if numeric:
                path = rng.choice(numeric)
                original = get_path(payload, path)
                spiked = round(to_number(original) * cfg.spike_factor, 3)  # type: ignore[operator]
                set_path(payload, path, int(spiked) if isinstance(original, int) else spiked)
                decision.flags.append(f"spike:{path}")
        if cfg.duplicate_rate and rng.random() < cfg.duplicate_rate:
            decision.duplicate = True
            decision.flags.append("duplicate")
        if cfg.out_of_order_rate and rng.random() < cfg.out_of_order_rate:
            decision.hold = True
            decision.flags.append("out_of_order")
        return decision


def _is_spikeable(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)
