"""Load domain schemas (``schemas/*.json``) and test scenarios (``scenarios/*.json``)."""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from telemetry_sim.builder import CompiledSchema, SchemaError
from telemetry_sim.generators import format_validation_error
from telemetry_sim.models import RunConfig
from telemetry_sim.schema import DomainSchema
from telemetry_sim.utils import deep_merge, dumps

if TYPE_CHECKING:
    from telemetry_sim.alerts import ExpectedAlert

log = logging.getLogger("telemetry_sim.registry")


class NotFoundError(LookupError):
    pass


class ConflictError(ValueError):
    pass


def describe_error(exc: BaseException) -> str:
    if isinstance(exc, ValidationError):
        return format_validation_error(exc)
    if isinstance(exc, json.JSONDecodeError):
        return f"invalid JSON at line {exc.lineno} column {exc.colno}: {exc.msg}"
    return str(exc)


def load_schema_file(path: Path) -> DomainSchema:
    return DomainSchema.model_validate(json.loads(path.read_text(encoding="utf-8")))


class SchemaRegistry:
    """Domain schemas, validated (including a probe build) when loaded."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self._schemas: dict[str, DomainSchema] = {}
        self._sources: dict[str, str] = {}
        self.errors: dict[str, str] = {}

    def load(self) -> SchemaRegistry:
        self._schemas.clear()
        self._sources.clear()
        self.errors.clear()
        if not self.directory.is_dir():
            log.warning("schema directory %s does not exist", self.directory)
            return self
        files = sorted(self.directory.glob("*.json")) + sorted((self.directory / "custom").glob("*.json"))
        for path in files:
            try:
                schema = load_schema_file(path)
                CompiledSchema(schema)
            except (OSError, json.JSONDecodeError, ValidationError, SchemaError) as exc:
                self.errors[path.name] = describe_error(exc)
                log.error("skipping schema %s: %s", path.name, self.errors[path.name])
                continue
            if schema.domain in self._schemas:
                self.errors[path.name] = (
                    f"duplicate domain {schema.domain!r} (already loaded from {self._sources[schema.domain]})"
                )
                log.error("skipping schema %s: %s", path.name, self.errors[path.name])
                continue
            self._schemas[schema.domain] = schema
            self._sources[schema.domain] = str(path)
        log.info("loaded %d domain schemas from %s", len(self._schemas), self.directory)
        return self

    def domains(self) -> list[str]:
        return sorted(self._schemas)

    def all(self) -> list[DomainSchema]:
        return [self._schemas[domain] for domain in self.domains()]

    def get(self, domain: str) -> DomainSchema:
        try:
            return self._schemas[domain]
        except KeyError:
            raise NotFoundError(
                f"unknown domain {domain!r}; available: {', '.join(self.domains())}"
            ) from None

    def source(self, domain: str) -> str | None:
        return self._sources.get(domain)

    def register(
        self, raw: Mapping[str, Any], *, persist: bool = False, overwrite: bool = False
    ) -> tuple[DomainSchema, Path | None]:
        schema = DomainSchema.model_validate(dict(raw))
        CompiledSchema(schema)
        if schema.domain in self._schemas and not overwrite:
            raise ConflictError(
                f"domain {schema.domain!r} already exists (pass overwrite=true to replace it)"
            )
        path: Path | None = None
        if persist:
            custom = self.directory / "custom"
            custom.mkdir(parents=True, exist_ok=True)
            path = custom / f"{schema.domain}.json"
            path.write_text(dumps(dict(raw), pretty=True) + "\n", encoding="utf-8")
        self._schemas[schema.domain] = schema
        self._sources[schema.domain] = str(path) if path else "api (in memory)"
        return schema, path


class ScenarioExpectation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rule_id: str
    device_index: int | None = None
    count: int | None = Field(default=None, ge=0)
    min_count: int | None = Field(default=None, ge=0)
    max_count: int | None = Field(default=None, ge=0)
    note: str | None = None

    def matches(self, alert: ExpectedAlert) -> bool:
        return alert.rule_id == self.rule_id and (
            self.device_index is None or alert.device_index == self.device_index
        )


class Scenario(BaseModel):
    """A named, reproducible test case: a run config plus the alerts it must produce."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,80}$")
    title: str
    description: str = ""
    domain: str
    tags: list[str] = Field(default_factory=list)
    run: dict[str, Any] = Field(default_factory=dict)
    expect: list[ScenarioExpectation] = Field(default_factory=list)
    exclusive: bool = Field(
        default=False, description="Fail if any alert other than the expected ones fires."
    )

    def to_run_config(self, patch: Mapping[str, Any] | None = None) -> RunConfig:
        data = deep_merge(self.run, dict(patch or {}))
        data["domain"] = self.domain
        data.setdefault("name", self.name)
        return RunConfig.model_validate(data)

    def summary(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "title": self.title,
            "domain": self.domain,
            "tags": self.tags,
            "description": self.description,
            "expect": [e.model_dump(exclude_none=True) for e in self.expect],
            "exclusive": self.exclusive,
        }


def check_scenario(scenario: Scenario, alerts: list[ExpectedAlert]) -> dict[str, Any]:
    """Did the run produce the alerts the scenario promises?"""
    results = []
    for expectation in scenario.expect:
        count = sum(1 for alert in alerts if expectation.matches(alert))
        ok = (
            (expectation.count is None or count == expectation.count)
            and (expectation.min_count is None or count >= expectation.min_count)
            and (expectation.max_count is None or count <= expectation.max_count)
        )
        results.append({**expectation.model_dump(exclude_none=True), "observed": count, "ok": ok})
    unexpected = (
        [a.to_dict() for a in alerts if not any(e.matches(a) for e in scenario.expect)]
        if scenario.exclusive
        else []
    )
    return {
        "scenario": scenario.name,
        "passed": all(r["ok"] for r in results) and not unexpected,
        "expectations": results,
        "unexpected_alerts": unexpected[:50],
    }


class ScenarioRegistry:
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self._scenarios: dict[str, Scenario] = {}
        self.errors: dict[str, str] = {}

    def load(self, schemas: SchemaRegistry | None = None) -> ScenarioRegistry:
        self._scenarios.clear()
        self.errors.clear()
        if not self.directory.is_dir():
            log.warning("scenario directory %s does not exist", self.directory)
            return self
        for path in sorted(self.directory.glob("*.json")):
            try:
                scenario = Scenario.model_validate(json.loads(path.read_text(encoding="utf-8")))
                config = scenario.to_run_config()
                if schemas is not None:
                    compiled = CompiledSchema(
                        schemas.get(scenario.domain),
                        overrides=config.overrides,
                        alert_overrides=config.alert_overrides,
                        extra_alerts=config.extra_alerts,
                        profiles=config.profiles,
                    )
                    for event in config.timeline:
                        compiled.build_patch(event.field, event.set)
            except (OSError, json.JSONDecodeError, ValidationError, SchemaError, NotFoundError) as exc:
                self.errors[path.name] = describe_error(exc)
                log.error("skipping scenario %s: %s", path.name, self.errors[path.name])
                continue
            self._scenarios[scenario.name] = scenario
        log.info("loaded %d scenarios from %s", len(self._scenarios), self.directory)
        return self

    def names(self) -> list[str]:
        return sorted(self._scenarios)

    def all(self) -> list[Scenario]:
        return [self._scenarios[name] for name in self.names()]

    def get(self, name: str) -> Scenario:
        try:
            return self._scenarios[name]
        except KeyError:
            raise NotFoundError(f"unknown scenario {name!r}; available: {', '.join(self.names())}") from None
