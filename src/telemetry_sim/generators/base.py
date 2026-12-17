"""Building blocks shared by every field generator.

A *spec* is the validated JSON description of a field (``{"$gen": "float", "mode": "inc"}``);
a *generator* is the stateful per-device object created from that spec which produces one
value per payload.
"""

from __future__ import annotations

import random
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, ClassVar

from pydantic import BaseModel, ConfigDict, Field

from telemetry_sim.expressions import random_functions
from telemetry_sim.utils import get_path

PROFILE_PREFIX = "$profile."
_MISSING = object()


class GeneratorSpecError(ValueError):
    """Raised when a ``$gen`` spec is invalid or cannot be instantiated."""


class BaseSpec(BaseModel):
    """Keys every generator accepts in addition to its own parameters."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True, frozen=True)

    gen: str = Field(alias="$gen")
    alias: str | None = Field(default=None, alias="as", description="Short name used by expressions/alerts.")
    unit: str | None = None
    description: str | None = None

    def raw(self) -> dict[str, Any]:
        """The spec as JSON again (used to merge overrides / timeline patches)."""
        return self.model_dump(by_alias=True, exclude_none=True, exclude_defaults=False)


def is_profile_ref(value: Any) -> bool:
    return isinstance(value, str) and value.startswith(PROFILE_PREFIX)


def check_number_or_ref(name: str, value: Any, *, allow_range: bool = False) -> None:
    """Validate params typed ``number | [low, high] | "$profile.key"``."""
    if value is None or isinstance(value, int | float):
        return
    if isinstance(value, str):
        if not is_profile_ref(value):
            raise ValueError(f"'{name}' must be a number or a '$profile.<key>' reference, got {value!r}")
        return
    if isinstance(value, list):
        if not allow_range:
            raise ValueError(f"'{name}' does not accept a range")
        if len(value) != 2:
            raise ValueError(f"'{name}' range must be [low, high], got {value!r}")
        if all(isinstance(v, int | float) for v in value) and value[0] > value[1]:
            raise ValueError(f"'{name}' range must be [low, high] with low <= high, got {value!r}")
        return
    raise ValueError(f"'{name}' has an unsupported value {value!r}")


@dataclass(slots=True)
class DeviceContext:
    """Everything a generator may know about the simulated device it belongs to."""

    index: int
    device_id: str
    profile: Mapping[str, Any]
    rng: random.Random
    run_id: str = "preview"
    domain: str = ""
    locale: str = "en_US"
    random_functions: dict[str, Callable[..., Any]] = field(init=False)

    def __post_init__(self) -> None:
        self.random_functions = random_functions(self.rng)

    def resolve(self, value: Any) -> Any:
        """Replace ``"$profile.<key>"`` references with this device's profile values."""
        if is_profile_ref(value):
            key = value[len(PROFILE_PREFIX) :]
            found = get_path(self.profile, key, default=_MISSING)
            if found is _MISSING:
                available = ", ".join(sorted(map(str, self.profile))) or "(no profile)"
                raise GeneratorSpecError(
                    f"device profile has no key '{key}' (referenced as {value!r}); available: {available}"
                )
            return found
        if isinstance(value, list):
            return [self.resolve(item) for item in value]
        if isinstance(value, dict):
            return {key: self.resolve(item) for key, item in value.items()}
        return value


@dataclass(slots=True)
class TickContext:
    """State of the payload currently being built for one device."""

    n: int  # 0-based payload index for this device
    seq: int  # 1-based sequence number
    dt: float  # simulated seconds between payloads
    t: float  # simulated seconds since the device started
    now: datetime  # payload timestamp (UTC)
    values: dict[str, Any]  # aliases computed so far in this payload
    prev: dict[str, Any] | None  # aliases from the previous payload
    scope: Mapping[str, Any]  # names visible to expressions/templates


class Generator(ABC):
    """Stateful producer of one field's values for one device."""

    #: ``measurement`` generators model sensor readings and are eligible for chaos
    #: injection (nulls/spikes); ``identity`` ones (ids, timestamps) are never mutated.
    kind: ClassVar[str] = "identity"

    def __init__(self, spec: BaseSpec, device: DeviceContext) -> None:
        self.spec = spec
        self.device = device

    @abstractmethod
    def next(self, tick: TickContext) -> Any:
        """Return the value for this payload (also exposed to expressions via ``as``)."""

    def render(self, value: Any) -> Any:
        """Convert the value into its on-the-wire representation (default: unchanged)."""
        return value

    def carry_over(self, previous: Generator) -> None:  # noqa: B027 - optional hook
        """Continue from ``previous`` when a timeline event swaps the generator mid-run."""


def to_float(value: Any, name: str) -> float:
    if isinstance(value, bool):
        raise GeneratorSpecError(f"'{name}' must be numeric, got a boolean")
    try:
        return float(value)
    except (TypeError, ValueError):
        raise GeneratorSpecError(f"'{name}' must be numeric, got {value!r}") from None


def optional_float(value: Any, name: str) -> float | None:
    return None if value is None else to_float(value, name)


def number_or_range(value: Any, name: str) -> float | tuple[float, float]:
    if isinstance(value, list):
        low, high = to_float(value[0], name), to_float(value[1], name)
        if low > high:
            raise GeneratorSpecError(f"'{name}' range must be [low, high], got {value!r}")
        return (low, high)
    return to_float(value, name)


def draw(value: float | tuple[float, float], rng: random.Random) -> float:
    if isinstance(value, tuple):
        return rng.uniform(value[0], value[1])
    return value


def clamp(value: float, low: float | None, high: float | None) -> float:
    if low is not None and value < low:
        return low
    if high is not None and value > high:
        return high
    return value
