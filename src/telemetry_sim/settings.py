"""Runtime settings resolved from environment variables (12-factor style).

Every setting has a sensible local default so ``telemetry-sim serve`` works straight
from a fresh clone, while Docker overrides them through ``SIM_*`` variables.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path

# src/telemetry_sim/settings.py -> project root is two levels above the package.
PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _resolve_dir(env_name: str, default_name: str) -> Path:
    value = os.getenv(env_name)
    if value:
        return Path(value).expanduser().resolve()
    cwd_candidate = Path.cwd() / default_name
    if cwd_candidate.exists():
        return cwd_candidate.resolve()
    return (PROJECT_ROOT / default_name).resolve()


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"Environment variable {name} must be an integer, got {raw!r}") from exc


def _env_str(name: str, default: str | None) -> str | None:
    raw = os.getenv(name)
    return raw if raw not in (None, "") else default


@dataclass(frozen=True, slots=True)
class Settings:
    schemas_dir: Path
    scenarios_dir: Path
    output_dir: Path
    data_dir: Path
    max_devices: int = 10_000
    max_payloads_per_run: int = 1_000_000
    max_active_runs: int = 10
    max_runs_retained: int = 100
    recent_payloads_buffer: int = 200
    log_level: str = "INFO"
    mqtt_host: str = "localhost"
    mqtt_port: int = 1883
    opensky_client_id: str | None = None
    opensky_client_secret: str | None = None

    @classmethod
    def from_env(cls) -> Settings:
        return cls(
            schemas_dir=_resolve_dir("SIM_SCHEMAS_DIR", "schemas"),
            scenarios_dir=_resolve_dir("SIM_SCENARIOS_DIR", "scenarios"),
            output_dir=_resolve_dir("SIM_OUTPUT_DIR", "output"),
            data_dir=_resolve_dir("SIM_DATA_DIR", "data"),
            max_devices=_env_int("SIM_MAX_DEVICES", 10_000),
            max_payloads_per_run=_env_int("SIM_MAX_PAYLOADS_PER_RUN", 1_000_000),
            max_active_runs=_env_int("SIM_MAX_ACTIVE_RUNS", 10),
            max_runs_retained=_env_int("SIM_MAX_RUNS_RETAINED", 100),
            recent_payloads_buffer=_env_int("SIM_RECENT_PAYLOADS", 200),
            log_level=(_env_str("SIM_LOG_LEVEL", "INFO") or "INFO").upper(),
            mqtt_host=_env_str("SIM_MQTT_HOST", "localhost") or "localhost",
            mqtt_port=_env_int("SIM_MQTT_PORT", 1883),
            opensky_client_id=_env_str("OPENSKY_CLIENT_ID", None),
            opensky_client_secret=_env_str("OPENSKY_CLIENT_SECRET", None),
        )

    @property
    def profiles_dir(self) -> Path:
        return self.data_dir / "profiles"

    def with_overrides(self, **changes: object) -> Settings:
        return replace(self, **changes)  # type: ignore[arg-type]


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings.from_env()
