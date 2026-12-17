"""Numeric fields: the ``inc`` / ``dec`` / ``stale`` behaviours and friends.

======== =====================================================================
mode     behaviour per payload
======== =====================================================================
inc      previous value + ``step``                (e.g. CO2 building up)
dec      previous value - ``step``                (e.g. fuel or battery draining)
stale    the start value, forever                 (a stuck / unchanged sensor)
random   uniform value in ``[min, max]``
walk     previous value +/- ``step`` (random walk), optional mean ``revert``
sine     ``start + amplitude * sin(2*pi*n/cycle)`` (daily load curves, tides...)
======== =====================================================================

``step`` and ``start`` accept a number, a ``[low, high]`` range (drawn per payload /
per device) or a ``"$profile.<key>"`` reference. When an ``inc``/``dec``/``walk`` value
crosses ``min``/``max`` the ``on_limit`` policy decides what happens: ``clamp`` (saturate),
``wrap`` (counter roll-over), ``bounce`` (reverse direction) or ``reset`` (back to start,
e.g. a refuelled tank).
"""

from __future__ import annotations

import math
from typing import Any, Literal

from pydantic import Field, model_validator

from telemetry_sim.generators.base import (
    BaseSpec,
    DeviceContext,
    Generator,
    GeneratorSpecError,
    TickContext,
    check_number_or_ref,
    clamp,
    draw,
    number_or_range,
    optional_float,
    to_float,
)

DEFAULT_FLOAT_PRECISION = 3


class NumericSpec(BaseSpec):
    gen: Literal["float", "int"] = Field(alias="$gen")
    mode: Literal["inc", "dec", "stale", "random", "walk", "sine"] = "stale"
    start: float | list[float] | str | None = None
    step: float | list[float] | str = 1.0
    min: float | str | None = None
    max: float | str | None = None
    on_limit: Literal["clamp", "wrap", "bounce", "reset"] = "clamp"
    revert: float = Field(default=0.0, ge=0.0, le=1.0)
    amplitude: float | str = 1.0
    cycle: int | None = Field(default=None, gt=0)
    period_s: float | None = Field(default=None, gt=0)
    phase: float = 0.0
    noise: float = Field(default=0.0, ge=0.0)
    precision: int | None = Field(default=None, ge=0, le=10)
    as_string: bool = False

    @model_validator(mode="after")
    def _check(self) -> NumericSpec:
        check_number_or_ref("start", self.start, allow_range=True)
        check_number_or_ref("step", self.step, allow_range=True)
        check_number_or_ref("min", self.min)
        check_number_or_ref("max", self.max)
        check_number_or_ref("amplitude", self.amplitude)
        if self.mode == "random" and (self.min is None or self.max is None):
            raise ValueError("mode 'random' needs both 'min' and 'max'")
        if self.mode == "sine" and self.cycle is None and self.period_s is None:
            raise ValueError("mode 'sine' needs 'cycle' (payloads per cycle) or 'period_s' (seconds)")
        if self.on_limit in ("wrap", "bounce") and (self.min is None or self.max is None):
            raise ValueError(f"on_limit '{self.on_limit}' needs both 'min' and 'max'")
        if isinstance(self.min, int | float) and isinstance(self.max, int | float) and self.min > self.max:
            raise ValueError(f"'min' ({self.min}) is greater than 'max' ({self.max})")
        return self


class NumericGenerator(Generator):
    kind = "measurement"

    def __init__(self, spec: NumericSpec, device: DeviceContext) -> None:
        super().__init__(spec, device)
        resolve = device.resolve
        self._lo = optional_float(resolve(spec.min), "min")
        self._hi = optional_float(resolve(spec.max), "max")
        if self._lo is not None and self._hi is not None and self._lo > self._hi:
            raise GeneratorSpecError(f"'min' ({self._lo}) is greater than 'max' ({self._hi})")
        self._step = number_or_range(resolve(spec.step), "step")
        self._amplitude = to_float(resolve(spec.amplitude), "amplitude")
        self._is_int = spec.gen == "int"
        self._precision = (
            0 if self._is_int else (spec.precision if spec.precision is not None else DEFAULT_FLOAT_PRECISION)
        )
        self._initial = self._initial_value(resolve(spec.start))
        self._base = self._initial  # walk mean-reversion target and sine midline
        self._value: float | None = None
        self._direction = -1.0 if spec.mode == "dec" else 1.0

    def _initial_value(self, start: Any) -> float:
        rng = self.device.rng
        if start is None:
            if self._lo is not None and self._hi is not None:
                value = rng.uniform(self._lo, self._hi)
            elif self._lo is not None:
                value = self._lo
            elif self._hi is not None:
                value = self._hi
            else:
                value = 0.0
        else:
            value = draw(number_or_range(start, "start"), rng)
        return clamp(value, self._lo, self._hi)

    def next(self, tick: TickContext) -> float | int:
        spec: NumericSpec = self.spec  # type: ignore[assignment]
        mode = spec.mode
        if mode == "sine":
            fraction = tick.n / spec.cycle if spec.cycle else tick.t / (spec.period_s or 1.0)
            value = self._base + self._amplitude * math.sin(2 * math.pi * fraction + math.radians(spec.phase))
            value = clamp(value, self._lo, self._hi)
        elif self._value is None:
            value = self._initial
        elif mode == "stale":
            value = self._value
        elif mode in ("inc", "dec"):
            value = self._apply_limit(self._value + self._direction * draw(self._step, self.device.rng))
        elif mode == "random":
            value = self.device.rng.uniform(self._lo, self._hi)  # type: ignore[arg-type]
        else:  # walk
            delta = abs(draw(self._step, self.device.rng))
            value = self._value + spec.revert * (self._base - self._value)
            value = self._apply_limit(value + self.device.rng.uniform(-delta, delta))
        self._value = value
        return self._finish(value)

    def _apply_limit(self, value: float) -> float:
        lo, hi = self._lo, self._hi
        above = hi is not None and value > hi
        below = lo is not None and value < lo
        if not (above or below):
            return value
        policy = self.spec.on_limit  # type: ignore[attr-defined]
        if policy == "clamp":
            return hi if above else lo  # type: ignore[return-value]
        if policy == "reset":
            return self._initial
        assert lo is not None and hi is not None  # guaranteed by the spec validator
        if policy == "wrap":
            span = hi - lo
            return lo + ((value - lo) % span) if span > 0 else lo
        # bounce: reflect off the limit and reverse direction
        if above:
            value, self._direction = hi - (value - hi), -1.0
        else:
            value, self._direction = lo + (lo - value), 1.0
        return clamp(value, lo, hi)

    def _finish(self, value: float) -> float | int:
        noise = self.spec.noise  # type: ignore[attr-defined]
        if noise:
            value = clamp(value + self.device.rng.uniform(-noise, noise), self._lo, self._hi)
        if self._is_int:
            return int(round(value))
        return round(value, self._precision)

    def render(self, value: Any) -> Any:
        if self.spec.as_string:  # type: ignore[attr-defined]
            return str(value) if self._is_int else f"{value:.{self._precision}f}"
        return value

    def carry_over(self, previous: Generator) -> None:
        if isinstance(previous, NumericGenerator) and previous._value is not None:
            self._value = clamp(previous._value, self._lo, self._hi)
            self._base = previous._value
            self._initial = previous._initial
