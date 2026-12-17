"""Identity & metadata fields: ids, sequence numbers, timestamps, strings, Faker data."""

from __future__ import annotations

import copy
import re
import string
import uuid
from datetime import timedelta
from functools import lru_cache
from typing import Any, Literal

from faker import Faker
from pydantic import Field, field_validator

from telemetry_sim.generators.base import (
    BaseSpec,
    DeviceContext,
    Generator,
    GeneratorSpecError,
    TickContext,
    check_number_or_ref,
    draw,
    number_or_range,
)
from telemetry_sim.utils import get_path, isoformat_z

_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def template_fields(template: str) -> list[str]:
    """Placeholder names in a ``str.format`` template (restricted to plain identifiers)."""
    names: list[str] = []
    try:
        parsed = list(string.Formatter().parse(template))
    except ValueError as exc:
        raise ValueError(f"invalid template {template!r}: {exc}") from None
    for _literal, field_name, _spec, _conversion in parsed:
        if field_name is None:
            continue
        if not _IDENTIFIER.match(field_name):
            raise ValueError(
                f"template placeholder {{{field_name}}} must be a plain name like {{seq}} or {{device_id}}"
            )
        names.append(field_name)
    return names


class UuidSpec(BaseSpec):
    gen: Literal["uuid"] = Field(alias="$gen")
    prefix: str = ""
    upper: bool = False


class UuidGenerator(Generator):
    def next(self, tick: TickContext) -> str:
        value = str(uuid.UUID(int=self.device.rng.getrandbits(128), version=4))
        spec: UuidSpec = self.spec  # type: ignore[assignment]
        return spec.prefix + (value.upper() if spec.upper else value)


class HexSpec(BaseSpec):
    """Random hex string, e.g. a 24-bit ICAO transponder address (``length: 6``)."""

    gen: Literal["hex"] = Field(alias="$gen")
    length: int = Field(default=6, ge=1, le=64)
    upper: bool = False
    mode: Literal["random", "stale"] = "stale"


class HexGenerator(Generator):
    def __init__(self, spec: HexSpec, device: DeviceContext) -> None:
        super().__init__(spec, device)
        self._fixed = self._draw() if spec.mode == "stale" else None

    def _draw(self) -> str:
        spec: HexSpec = self.spec  # type: ignore[assignment]
        value = f"{self.device.rng.getrandbits(spec.length * 4):0{spec.length}x}"
        return value.upper() if spec.upper else value

    def next(self, tick: TickContext) -> str:
        return self._fixed if self._fixed is not None else self._draw()


class SequenceSpec(BaseSpec):
    gen: Literal["sequence"] = Field(alias="$gen")
    start: int = 1
    step: int = 1


class SequenceGenerator(Generator):
    def next(self, tick: TickContext) -> int:
        spec: SequenceSpec = self.spec  # type: ignore[assignment]
        return spec.start + tick.n * spec.step


class DeviceIdSpec(BaseSpec):
    gen: Literal["device_id"] = Field(alias="$gen")


class DeviceIdGenerator(Generator):
    def next(self, tick: TickContext) -> str:
        return self.device.device_id


class TimestampSpec(BaseSpec):
    """Payload time (simulated or wall clock) in several formats, with optional offset."""

    gen: Literal["timestamp"] = Field(alias="$gen")
    format: Literal["iso", "iso_ms", "epoch", "epoch_ms", "date", "time"] = "iso"
    offset_s: float | list[float] = 0.0

    @field_validator("offset_s")
    @classmethod
    def _offset(cls, value: Any) -> Any:
        check_number_or_ref("offset_s", value, allow_range=True)
        return value


class TimestampGenerator(Generator):
    def __init__(self, spec: TimestampSpec, device: DeviceContext) -> None:
        super().__init__(spec, device)
        self._offset = number_or_range(spec.offset_s, "offset_s")

    def next(self, tick: TickContext) -> str | int:
        spec: TimestampSpec = self.spec  # type: ignore[assignment]
        offset = draw(self._offset, self.device.rng)
        moment = tick.now + timedelta(seconds=offset) if offset else tick.now
        fmt = spec.format
        if fmt == "iso":
            return isoformat_z(moment)
        if fmt == "iso_ms":
            return isoformat_z(moment, milliseconds=True)
        if fmt == "epoch":
            return int(moment.timestamp())
        if fmt == "epoch_ms":
            return int(moment.timestamp() * 1000)
        if fmt == "date":
            return moment.date().isoformat()
        return moment.time().replace(microsecond=0).isoformat()


class TemplateSpec(BaseSpec):
    """``str.format`` template. Placeholders: ``device_id index device_index seq n run_id domain``,
    any alias computed earlier in the payload, and top-level profile keys."""

    gen: Literal["template"] = Field(alias="$gen")
    value: str

    @field_validator("value")
    @classmethod
    def _placeholders(cls, value: str) -> str:
        template_fields(value)
        return value


class TemplateGenerator(Generator):
    def next(self, tick: TickContext) -> str:
        device = self.device
        mapping: dict[str, Any] = {key: val for key, val in device.profile.items() if isinstance(key, str)}
        mapping.update(
            device_id=device.device_id,
            index=device.index + 1,
            device_index=device.index,
            seq=tick.seq,
            n=tick.n,
            run_id=device.run_id,
            domain=device.domain,
        )
        mapping.update(tick.values)
        try:
            return self.spec.value.format_map(mapping)  # type: ignore[attr-defined]
        except KeyError as exc:
            raise GeneratorSpecError(
                f"template {self.spec.value!r} uses unknown placeholder {exc}"  # type: ignore[attr-defined]
            ) from None
        except (ValueError, TypeError) as exc:
            raise GeneratorSpecError(f"template {self.spec.value!r} failed: {exc}") from None  # type: ignore[attr-defined]


class ConstSpec(BaseSpec):
    gen: Literal["const"] = Field(alias="$gen")
    value: Any = None


class ConstGenerator(Generator):
    def __init__(self, spec: ConstSpec, device: DeviceContext) -> None:
        super().__init__(spec, device)
        self._value = device.resolve(spec.value)

    def next(self, tick: TickContext) -> Any:
        return copy.deepcopy(self._value) if isinstance(self._value, dict | list) else self._value


class ProfileSpec(BaseSpec):
    gen: Literal["profile"] = Field(alias="$gen")
    key: str
    default: Any = None


class ProfileGenerator(Generator):
    def next(self, tick: TickContext) -> Any:
        spec: ProfileSpec = self.spec  # type: ignore[assignment]
        return get_path(self.device.profile, spec.key, default=spec.default)


@lru_cache(maxsize=16)
def get_faker(locale: str) -> Faker:
    try:
        return Faker(locale)
    except (AttributeError, ValueError) as exc:
        raise GeneratorSpecError(f"unsupported Faker locale {locale!r}: {exc}") from None


class FakerSpec(BaseSpec):
    """Any public Faker provider method, e.g. ``company``, ``iban``, ``license_plate``."""

    gen: Literal["faker"] = Field(alias="$gen")
    method: str
    args: list[Any] = Field(default_factory=list)
    kwargs: dict[str, Any] = Field(default_factory=dict)
    mode: Literal["random", "stale"] = "random"
    locale: str | None = None

    @field_validator("method")
    @classmethod
    def _method(cls, value: str) -> str:
        if not _IDENTIFIER.match(value) or value.startswith("_"):
            raise ValueError(f"invalid Faker method name {value!r}")
        return value


class FakerGenerator(Generator):
    def __init__(self, spec: FakerSpec, device: DeviceContext) -> None:
        super().__init__(spec, device)
        self._locale = spec.locale or device.locale
        faker = get_faker(self._locale)
        method = getattr(faker, spec.method, None)
        if method is None or not callable(method):
            raise GeneratorSpecError(f"Faker has no method {spec.method!r} for locale {self._locale!r}")
        self._fixed: Any = None
        self._has_fixed = False

    def _call(self) -> Any:
        spec: FakerSpec = self.spec  # type: ignore[assignment]
        faker = get_faker(self._locale)
        # Re-seed from the device RNG so output is reproducible per device and seed.
        faker.seed_instance(self.device.rng.getrandbits(64))
        try:
            return getattr(faker, spec.method)(*spec.args, **spec.kwargs)
        except Exception as exc:  # noqa: BLE001 - surface provider errors as spec errors
            raise GeneratorSpecError(f"Faker method {spec.method!r} failed: {exc}") from None

    def next(self, tick: TickContext) -> Any:
        if self.spec.mode == "stale":  # type: ignore[attr-defined]
            if not self._has_fixed:
                self._fixed, self._has_fixed = self._call(), True
            return self._fixed
        return self._call()
