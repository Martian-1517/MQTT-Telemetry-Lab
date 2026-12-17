"""Pydantic models describing a *domain schema* file (``schemas/<domain>.json``).

A domain schema is a payload template grounded in an open standard (Open Banking,
OpenSky/ADS-B, COVESA VSS, ISO 15143-3, HL7 FHIR, GS1 EPCIS, ...) plus the alert rules a
correct consumer application is expected to implement.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from telemetry_sim.generators import parse_spec, template_fields

Severity = Literal["info", "warning", "critical"]
SEVERITY_RANK: dict[str, int] = {"info": 0, "warning": 1, "critical": 2}

ConditionOp = Literal[
    ">",
    ">=",
    "<",
    "<=",
    "==",
    "!=",
    "in",
    "not_in",
    "between",
    "outside",
    "contains",
    "not_contains",
    "empty",
    "not_empty",
    "outside_geofence",
    "inside_geofence",
]
VALUELESS_OPS = frozenset({"empty", "not_empty", "outside_geofence", "inside_geofence"})
RANGE_OPS = frozenset({"between", "outside"})
LIST_OPS = frozenset({"in", "not_in"})
GEOFENCE_OPS = frozenset({"outside_geofence", "inside_geofence"})


class StandardRef(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    url: str | None = None
    notes: str | None = None


def _is_ref(value: Any) -> bool:
    return isinstance(value, str) and value.startswith("$profile.")


class ConditionSpec(BaseModel):
    """One comparison against a payload field (dotted path or ``as`` alias)."""

    model_config = ConfigDict(extra="forbid")

    field: str
    op: ConditionOp
    value: Any = None
    value_field: str | None = Field(default=None, description="Compare against another payload field.")
    of: Literal["value", "delta", "abs_delta"] = Field(
        default="value", description="Evaluate the value itself or its change since the previous payload."
    )
    lon_field: str | None = None
    center: list[float | str] | None = None
    radius_m: float | str | None = None

    @model_validator(mode="after")
    def _check(self) -> ConditionSpec:
        op = self.op
        if op in GEOFENCE_OPS:
            if not self.lon_field or not self.center or self.radius_m is None:
                raise ValueError(f"op '{op}' needs 'lon_field', 'center' [lat, lon] and 'radius_m'")
            if len(self.center) != 2:
                raise ValueError("'center' must be [latitude, longitude]")
            return self
        if op in VALUELESS_OPS:
            return self
        if self.value is None and self.value_field is None:
            raise ValueError(f"op '{op}' needs 'value' or 'value_field'")
        if (
            op in RANGE_OPS
            and self.value_field is None
            and not (isinstance(self.value, list) and len(self.value) == 2)
        ):
            raise ValueError(f"op '{op}' needs 'value' as [low, high]")
        if (
            op in LIST_OPS
            and self.value_field is None
            and not isinstance(self.value, list)
            and not _is_ref(self.value)
        ):
            raise ValueError(f"op '{op}' needs 'value' as a list")
        return self


class AlertRuleSpec(BaseModel):
    """An alert a correct application must raise.

    Either a single condition (``field`` + ``op`` + ``value``) or a compound rule using
    ``all`` / ``any``. ``trigger: edge`` raises once when the condition becomes true (and
    re-arms when it clears); ``level`` raises on every payload while it holds.
    ``consecutive`` debounces: the condition must hold for N payloads in a row.
    """

    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^[A-Za-z0-9_.:-]{1,64}$")
    description: str = ""
    severity: Severity = "warning"
    field: str | None = None
    op: ConditionOp | None = None
    value: Any = None
    value_field: str | None = None
    of: Literal["value", "delta", "abs_delta"] = "value"
    lon_field: str | None = None
    center: list[float | str] | None = None
    radius_m: float | str | None = None
    all: list[ConditionSpec] | None = None
    any: list[ConditionSpec] | None = None
    trigger: Literal["edge", "level"] = "edge"
    consecutive: int = Field(default=1, ge=1, le=10_000)
    message: str | None = None
    enabled: bool = True

    @model_validator(mode="after")
    def _shape(self) -> AlertRuleSpec:
        simple = self.field is not None or self.op is not None
        shapes = sum([simple, self.all is not None, self.any is not None])
        if shapes != 1:
            raise ValueError("an alert rule needs exactly one of: 'field' + 'op', 'all' or 'any'")
        if simple:
            if self.field is None or self.op is None:
                raise ValueError("a simple alert rule needs both 'field' and 'op'")
            self._simple_condition()  # validates the condition shape
        elif not (self.all or self.any):
            raise ValueError("'all' / 'any' must contain at least one condition")
        return self

    def _simple_condition(self) -> ConditionSpec:
        return ConditionSpec(
            field=self.field,  # type: ignore[arg-type]
            op=self.op,  # type: ignore[arg-type]
            value=self.value,
            value_field=self.value_field,
            of=self.of,
            lon_field=self.lon_field,
            center=self.center,
            radius_m=self.radius_m,
        )

    def conditions(self) -> tuple[Literal["all", "any"], list[ConditionSpec]]:
        if self.all is not None:
            return "all", list(self.all)
        if self.any is not None:
            return "any", list(self.any)
        return "all", [self._simple_condition()]


class DomainSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")

    domain: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")
    version: str = "1.0.0"
    title: str
    description: str = ""
    industry: str = ""
    standards: list[StandardRef] = Field(default_factory=list)
    locale: str = "en_US"
    device_id: str | dict[str, Any] = Field(
        default="{domain}-{index:04d}",
        description="Format string (placeholders: index (1-based), index0, domain, hex6, hex8 and any "
        "top-level profile key) or a generator spec such as {'$gen': 'faker', 'method': 'vin'}.",
    )
    topic: str = Field(
        default="dt/telemetry-lab/{domain}/{device_id}/telemetry",
        description="MQTT topic template (AWS IoT topic-design style: dt/<app>/<context>/<thing>/<type>).",
    )
    default_tick: float = Field(
        default=1.0, gt=0, description="Simulated seconds between payloads in burst mode."
    )
    message_id_field: str | None = None
    timestamp_field: str | None = None
    profiles: list[dict[str, Any]] = Field(default_factory=list)
    variables: dict[str, Any] = Field(default_factory=dict)
    payload: dict[str, Any]
    alerts: list[AlertRuleSpec] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)

    @field_validator("device_id", "topic")
    @classmethod
    def _templates(cls, value: str | dict[str, Any]) -> str | dict[str, Any]:
        if isinstance(value, dict):
            parse_spec(value, "device_id")
        else:
            template_fields(value)
        return value

    @model_validator(mode="after")
    def _unique_rules(self) -> DomainSchema:
        seen: set[str] = set()
        for rule in self.alerts:
            if rule.id in seen:
                raise ValueError(f"duplicate alert rule id {rule.id!r}")
            seen.add(rule.id)
        return self

    def summary(self) -> dict[str, Any]:
        return {
            "domain": self.domain,
            "title": self.title,
            "industry": self.industry,
            "version": self.version,
            "description": self.description,
            "standards": [standard.model_dump(exclude_none=True) for standard in self.standards],
            "default_tick_s": self.default_tick,
            "profiles": len(self.profiles),
            "alerts": [
                {"id": rule.id, "severity": rule.severity, "description": rule.description}
                for rule in self.alerts
                if rule.enabled
            ],
        }
