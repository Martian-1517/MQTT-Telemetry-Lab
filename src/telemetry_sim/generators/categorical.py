"""Categorical fields: pick from a list of values, or booleans."""

from __future__ import annotations

import copy
from typing import Any, Literal

from pydantic import Field, model_validator

from telemetry_sim.generators.base import (
    BaseSpec,
    DeviceContext,
    Generator,
    GeneratorSpecError,
    TickContext,
    is_profile_ref,
)


class ChoiceSpec(BaseSpec):
    """``random`` picks each payload (optionally ``weights``), ``cycle`` rotates in order,
    ``stale`` picks once per device and keeps it."""

    gen: Literal["choice"] = Field(alias="$gen")
    values: list[Any] | str
    weights: list[float] | None = None
    mode: Literal["random", "cycle", "stale"] = "random"

    @model_validator(mode="after")
    def _check(self) -> ChoiceSpec:
        if isinstance(self.values, str):
            if not is_profile_ref(self.values):
                raise ValueError("'values' must be a list or a '$profile.<key>' reference")
            return self
        if not self.values:
            raise ValueError("'values' must not be empty")
        if self.weights is not None:
            if len(self.weights) != len(self.values):
                raise ValueError("'weights' must have the same length as 'values'")
            if any(w < 0 for w in self.weights) or sum(self.weights) <= 0:
                raise ValueError("'weights' must be non-negative and not all zero")
        return self


class ChoiceGenerator(Generator):
    kind = "measurement"

    def __init__(self, spec: ChoiceSpec, device: DeviceContext) -> None:
        super().__init__(spec, device)
        values = device.resolve(spec.values)
        if not isinstance(values, list) or not values:
            raise GeneratorSpecError("'values' must resolve to a non-empty list")
        if spec.weights is not None and len(spec.weights) != len(values):
            raise GeneratorSpecError("'weights' must have the same length as 'values'")
        self._values = values
        self._picked: Any = None
        self._has_pick = False

    def next(self, tick: TickContext) -> Any:
        spec: ChoiceSpec = self.spec  # type: ignore[assignment]
        rng = self.device.rng
        if spec.mode == "cycle":
            value = self._values[tick.n % len(self._values)]
        elif spec.mode == "stale" and self._has_pick:
            value = self._picked
        else:
            value = (
                rng.choices(self._values, weights=spec.weights)[0]
                if spec.weights
                else rng.choice(self._values)
            )
            if spec.mode == "stale":
                self._picked, self._has_pick = value, True
        return copy.deepcopy(value) if isinstance(value, dict | list) else value


class BoolSpec(BaseSpec):
    """``random`` is True with ``probability``; ``stale`` keeps one value; ``toggle`` flips
    every ``every`` payloads."""

    gen: Literal["bool"] = Field(alias="$gen")
    mode: Literal["random", "stale", "toggle"] = "random"
    probability: float = Field(default=0.5, ge=0.0, le=1.0)
    start: bool | str | None = None
    every: int = Field(default=1, ge=1)

    @model_validator(mode="after")
    def _check(self) -> BoolSpec:
        if isinstance(self.start, str) and not is_profile_ref(self.start):
            raise ValueError("'start' must be true/false or a '$profile.<key>' reference")
        return self


class BoolGenerator(Generator):
    kind = "measurement"

    def __init__(self, spec: BoolSpec, device: DeviceContext) -> None:
        super().__init__(spec, device)
        start = device.resolve(spec.start)
        self._initial = bool(start) if start is not None else device.rng.random() < spec.probability

    def next(self, tick: TickContext) -> bool:
        spec: BoolSpec = self.spec  # type: ignore[assignment]
        if spec.mode == "stale":
            return self._initial
        if spec.mode == "toggle":
            return self._initial if (tick.n // spec.every) % 2 == 0 else not self._initial
        return self.device.rng.random() < spec.probability
