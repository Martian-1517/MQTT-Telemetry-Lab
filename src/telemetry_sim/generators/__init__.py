"""Generator registry: maps ``"$gen"`` names to their spec model and implementation."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from pydantic import ValidationError

from telemetry_sim.generators.base import (
    PROFILE_PREFIX,
    BaseSpec,
    DeviceContext,
    Generator,
    GeneratorSpecError,
    TickContext,
    is_profile_ref,
)
from telemetry_sim.generators.categorical import BoolGenerator, BoolSpec, ChoiceGenerator, ChoiceSpec
from telemetry_sim.generators.derived import ExprGenerator, ExprSpec
from telemetry_sim.generators.identity import (
    ConstGenerator,
    ConstSpec,
    DeviceIdGenerator,
    DeviceIdSpec,
    FakerGenerator,
    FakerSpec,
    HexGenerator,
    HexSpec,
    ProfileGenerator,
    ProfileSpec,
    SequenceGenerator,
    SequenceSpec,
    TemplateGenerator,
    TemplateSpec,
    TimestampGenerator,
    TimestampSpec,
    UuidGenerator,
    UuidSpec,
    get_faker,
    template_fields,
)
from telemetry_sim.generators.numeric import NumericGenerator, NumericSpec

GENERATORS: dict[str, tuple[type[BaseSpec], type[Generator]]] = {
    "float": (NumericSpec, NumericGenerator),
    "int": (NumericSpec, NumericGenerator),
    "choice": (ChoiceSpec, ChoiceGenerator),
    "bool": (BoolSpec, BoolGenerator),
    "expr": (ExprSpec, ExprGenerator),
    "uuid": (UuidSpec, UuidGenerator),
    "hex": (HexSpec, HexGenerator),
    "sequence": (SequenceSpec, SequenceGenerator),
    "device_id": (DeviceIdSpec, DeviceIdGenerator),
    "timestamp": (TimestampSpec, TimestampGenerator),
    "template": (TemplateSpec, TemplateGenerator),
    "const": (ConstSpec, ConstGenerator),
    "profile": (ProfileSpec, ProfileGenerator),
    "faker": (FakerSpec, FakerGenerator),
}

MEASUREMENT_GENERATORS = frozenset(name for name, (_, cls) in GENERATORS.items() if cls.kind == "measurement")


def format_validation_error(exc: ValidationError) -> str:
    parts = []
    for error in exc.errors():
        location = ".".join(str(item) for item in error.get("loc", ()) if item != "__root__")
        message = error.get("msg", "invalid value").removeprefix("Value error, ")
        parts.append(f"{location}: {message}" if location else message)
    return "; ".join(parts)


def parse_spec(raw: Mapping[str, Any], where: str = "") -> BaseSpec:
    """Validate a ``{"$gen": ...}`` dict into its spec model."""
    gen = raw.get("$gen")
    prefix = f"{where}: " if where else ""
    if gen not in GENERATORS:
        available = ", ".join(sorted(GENERATORS))
        raise GeneratorSpecError(f"{prefix}unknown generator {gen!r}; available: {available}")
    spec_cls = GENERATORS[gen][0]
    try:
        return spec_cls.model_validate(dict(raw))
    except ValidationError as exc:
        raise GeneratorSpecError(f"{prefix}{format_validation_error(exc)}") from None


def build_generator(spec: BaseSpec, device: DeviceContext, where: str = "") -> Generator:
    """Instantiate the per-device generator for a validated spec."""
    gen_cls = GENERATORS[spec.gen][1]
    try:
        return gen_cls(spec, device)
    except GeneratorSpecError as exc:
        raise GeneratorSpecError(f"{where}: {exc}" if where else str(exc)) from None
    except (TypeError, ValueError) as exc:
        raise GeneratorSpecError(f"{where}: {exc}" if where else str(exc)) from None


__all__ = [
    "GENERATORS",
    "MEASUREMENT_GENERATORS",
    "PROFILE_PREFIX",
    "BaseSpec",
    "DeviceContext",
    "Generator",
    "GeneratorSpecError",
    "TickContext",
    "build_generator",
    "format_validation_error",
    "get_faker",
    "is_profile_ref",
    "parse_spec",
    "template_fields",
]
