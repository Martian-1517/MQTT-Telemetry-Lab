"""Derived fields computed from other fields with a safe expression (``"$gen": "expr"``).

Examples::

    {"$gen": "expr", "as": "odometer", "start": [1000, 5000],
     "expr": "prev.odometer + speed * dt / 3600"}          # km from km/h
    {"$gen": "expr", "expr": "'Credit' if balance >= 0 else 'Debit'"}

``start`` (number, ``[low, high]`` range or ``"$profile.<key>"``) is used for the first
payload, which is what makes ``prev.<alias>`` references possible.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Any, Literal

from pydantic import Field, field_validator

from telemetry_sim.expressions import Expression, ExpressionError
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
)
from telemetry_sim.generators.numeric import DEFAULT_FLOAT_PRECISION


@lru_cache(maxsize=1024)
def compile_expression(source: str) -> Expression:
    return Expression(source)


class ExprSpec(BaseSpec):
    gen: Literal["expr"] = Field(alias="$gen")
    expr: str
    start: Any = None
    min: float | str | None = None
    max: float | str | None = None
    noise: float = Field(default=0.0, ge=0.0)
    precision: int | None = Field(default=None, ge=0, le=10)
    cast: Literal["int", "float", "str", "bool"] | None = None
    as_string: bool = False

    @field_validator("expr")
    @classmethod
    def _compiles(cls, value: str) -> str:
        try:
            compile_expression(value)
        except ExpressionError as exc:
            raise ValueError(str(exc)) from None
        return value

    @field_validator("min", "max")
    @classmethod
    def _bounds(cls, value: Any) -> Any:
        check_number_or_ref("bound", value)
        return value


_CASTS = {
    "int": lambda v: int(round(v)) if isinstance(v, float) else int(v),
    "float": float,
    "str": str,
    "bool": bool,
}


class ExprGenerator(Generator):
    kind = "measurement"

    def __init__(self, spec: ExprSpec, device: DeviceContext) -> None:
        super().__init__(spec, device)
        self._expr = compile_expression(spec.expr)
        self._lo = optional_float(device.resolve(spec.min), "min")
        self._hi = optional_float(device.resolve(spec.max), "max")
        start = device.resolve(spec.start)
        if isinstance(start, list):
            start = draw(number_or_range(start, "start"), device.rng)
        self._start = start
        self._has_start = spec.start is not None
        self._first = True

    def next(self, tick: TickContext) -> Any:
        if self._first and self._has_start:
            value = self._start
        else:
            try:
                value = self._expr.evaluate(tick.scope, tick.prev, self.device.random_functions)
            except ExpressionError as exc:
                raise GeneratorSpecError(str(exc)) from None
        self._first = False
        return self._finish(value)

    def _finish(self, value: Any) -> Any:
        spec: ExprSpec = self.spec  # type: ignore[assignment]
        if spec.cast is not None:
            try:
                value = _CASTS[spec.cast](value)
            except (TypeError, ValueError) as exc:
                raise GeneratorSpecError(f"cannot cast {value!r} to {spec.cast}: {exc}") from None
        if isinstance(value, bool) or not isinstance(value, int | float):
            return value
        if spec.noise:
            value += self.device.rng.uniform(-spec.noise, spec.noise)
        value = clamp(value, self._lo, self._hi)
        if isinstance(value, float):
            value = round(value, spec.precision if spec.precision is not None else DEFAULT_FLOAT_PRECISION)
        return value

    def render(self, value: Any) -> Any:
        spec: ExprSpec = self.spec  # type: ignore[assignment]
        if spec.as_string and isinstance(value, int | float) and not isinstance(value, bool):
            if isinstance(value, int):
                return str(value)
            return f"{value:.{spec.precision if spec.precision is not None else 2}f}"
        return value

    def carry_over(self, previous: Generator) -> None:
        # A swapped-in expression keeps running from the previous payload's values.
        self._first = False
