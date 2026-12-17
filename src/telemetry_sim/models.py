"""Request/config models for simulation runs (what you POST from Postman)."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from telemetry_sim.chaos import ChaosConfig
from telemetry_sim.schema import AlertRuleSpec
from telemetry_sim.utils import ensure_safe_filename


class _SinkBase(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ConsoleSinkConfig(_SinkBase):
    """Print payloads/alerts to the terminal running the simulator (or `docker compose logs`)."""

    type: Literal["console"] = "console"
    format: Literal["summary", "json", "pretty"] = "summary"
    every: int = Field(default=1, ge=1, description="Print every Nth payload (alerts are always printed).")
    show_alerts: bool = True
    alerts_only: bool = False


class CsvSinkConfig(_SinkBase):
    """Write flattened payloads (and expected alerts) to CSV under output/<run_id>/."""

    type: Literal["csv"] = "csv"
    filename: str = "payloads.csv"
    alerts_filename: str | None = "alerts.csv"
    delimiter: str = Field(default=",", min_length=1, max_length=1)

    @field_validator("filename", "alerts_filename")
    @classmethod
    def _safe(cls, value: str | None) -> str | None:
        return ensure_safe_filename(value) if value is not None else None


class JsonlSinkConfig(_SinkBase):
    """Write one JSON payload per line under output/<run_id>/."""

    type: Literal["jsonl"] = "jsonl"
    filename: str = "payloads.jsonl"
    envelope: bool = Field(default=False, description="Wrap each payload with device/seq/chaos metadata.")

    @field_validator("filename")
    @classmethod
    def _safe(cls, value: str) -> str:
        return ensure_safe_filename(value)


class WebhookSinkConfig(_SinkBase):
    """HTTP POST every payload to the application under test."""

    type: Literal["webhook"] = "webhook"
    url: str
    method: Literal["POST", "PUT"] = "POST"
    headers: dict[str, str] = Field(default_factory=dict)
    timeout: float = Field(default=5.0, gt=0, le=120)
    retries: int = Field(default=2, ge=0, le=10)
    concurrency: int = Field(default=10, ge=1, le=500)
    ordered: bool = Field(
        default=True,
        description="Deliver each device's payloads in order (still parallel across devices).",
    )
    batch_size: int = Field(default=1, ge=1, le=1000, description="> 1 sends JSON arrays of payloads.")

    @field_validator("url")
    @classmethod
    def _http(cls, value: str) -> str:
        if not value.startswith(("http://", "https://")):
            raise ValueError("url must start with http:// or https://")
        return value


class MqttTlsConfig(_SinkBase):
    """TLS material, e.g. for AWS IoT Core (port 8883, X.509 device certificate)."""

    ca_certs: str | None = None
    certfile: str | None = None
    keyfile: str | None = None


class MqttSinkConfig(_SinkBase):
    """Publish every payload to an MQTT broker (local Mosquitto or AWS IoT Core)."""

    type: Literal["mqtt"] = "mqtt"
    host: str | None = Field(default=None, description="Defaults to SIM_MQTT_HOST.")
    port: int | None = Field(default=None, ge=1, le=65535, description="Defaults to SIM_MQTT_PORT.")
    topic: str | None = Field(default=None, description="Topic template; defaults to the schema's topic.")
    qos: Literal[0, 1, 2] = 0
    retain: bool = False
    client_id: str | None = None
    username: str | None = None
    password: str | None = None
    keepalive: int = Field(default=60, ge=5, le=3600)
    tls: MqttTlsConfig | None = None


class MemorySinkConfig(_SinkBase):
    """Keep payloads in memory (used by previews and tests)."""

    type: Literal["memory"] = "memory"
    max_items: int = Field(default=10_000, ge=1, le=1_000_000)


SinkConfig = Annotated[
    ConsoleSinkConfig
    | CsvSinkConfig
    | JsonlSinkConfig
    | WebhookSinkConfig
    | MqttSinkConfig
    | MemorySinkConfig,
    Field(discriminator="type"),
]


class TimelineEvent(BaseModel):
    """Change one field's behaviour at a given payload number - e.g. a sensor starts failing."""

    model_config = ConfigDict(extra="forbid")

    at: int = Field(ge=1, description="Payload sequence number (per device) when the change applies.")
    field: str = Field(description="Dotted payload path or alias.")
    set: Any = Field(
        description="Partial generator spec to merge, a full {'$gen': ...} spec, or a literal value."
    )
    devices: list[int] | None = Field(
        default=None, description="0-based device indices; omit for all devices."
    )
    note: str | None = None


class RunConfig(BaseModel):
    """Everything that defines a simulation run."""

    model_config = ConfigDict(extra="forbid")

    domain: str = Field(description="Schema to simulate, e.g. 'vehicle', 'bank', 'flight'.")
    name: str | None = Field(default=None, max_length=120)
    limit: int = Field(default=10, ge=1, description="Payloads generated PER DEVICE.")
    period: float = Field(default=1.0, ge=0, le=86_400, description="Seconds between payloads (0 = burst).")
    devices: int = Field(default=1, ge=1)
    jitter: float = Field(default=0.0, ge=0, le=1, description="Random +/- fraction of the period.")
    ramp_up: float = Field(default=0.0, ge=0, le=3600, description="Seconds to stagger device start times.")
    seed: int | None = Field(
        default=None, description="Same seed + config = identical data. Random if omitted."
    )
    clock: Literal["simulated", "realtime"] = "simulated"
    start_time: datetime | None = Field(
        default=None, description="Simulated clock start (default: now, UTC)."
    )
    tick: float | None = Field(
        default=None,
        gt=0,
        description="Simulated seconds per payload (default: period, or the schema's default).",
    )
    sinks: list[SinkConfig] = Field(default_factory=lambda: [ConsoleSinkConfig()])
    overrides: dict[str, Any] = Field(default_factory=dict, description="Field path/alias -> spec patch.")
    timeline: list[TimelineEvent] = Field(default_factory=list)
    chaos: ChaosConfig = Field(default_factory=ChaosConfig)
    alert_overrides: dict[str, dict[str, Any]] = Field(default_factory=dict)
    extra_alerts: list[AlertRuleSpec] = Field(default_factory=list)
    profiles: list[dict[str, Any]] | None = None
    profiles_file: str | None = Field(default=None, description="File name under data/profiles/.")
    save_artifacts: bool = Field(default=True, description="Write manifest.json + expected_alerts.jsonl.")

    @field_validator("sinks", mode="before")
    @classmethod
    def _sink_shorthand(cls, value: Any) -> Any:
        """Allow ``"sinks": ["console", "csv"]`` as shorthand for default configs."""
        if isinstance(value, str):
            value = [value]
        if isinstance(value, list):
            return [{"type": item} if isinstance(item, str) else item for item in value]
        return value

    @field_validator("profiles_file")
    @classmethod
    def _safe_profiles(cls, value: str | None) -> str | None:
        return ensure_safe_filename(value) if value is not None else None

    @model_validator(mode="after")
    def _check(self) -> RunConfig:
        if self.profiles is not None and self.profiles_file is not None:
            raise ValueError("use either 'profiles' or 'profiles_file', not both")
        if self.profiles is not None and not self.profiles:
            raise ValueError("'profiles' must not be empty")
        for event in self.timeline:
            if event.at > self.limit:
                raise ValueError(
                    f"timeline event for {event.field!r} at {event.at} is beyond limit {self.limit}"
                )
            if event.devices and any(i < 0 or i >= self.devices for i in event.devices):
                raise ValueError(
                    f"timeline event for {event.field!r} targets a device index outside 0..{self.devices - 1}"
                )
        return self

    @property
    def total_payloads(self) -> int:
        return self.limit * self.devices
