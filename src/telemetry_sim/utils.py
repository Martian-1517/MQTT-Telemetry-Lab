"""Small, dependency-free helpers shared across the simulator."""

from __future__ import annotations

import json
import math
import re
import secrets
from collections.abc import Iterator, Mapping
from datetime import UTC, date, datetime
from typing import Any

PATH_SEPARATOR = "."
_SAFE_FILENAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SLUG = re.compile(r"[^a-z0-9]+")
_MISSING = object()


class PathNotFoundError(KeyError):
    """Raised when a dotted path does not exist in a payload."""


def split_path(path: str) -> list[str]:
    return [part for part in path.split(PATH_SEPARATOR) if part != ""]


def get_path(data: Any, path: str, default: Any = _MISSING) -> Any:
    """Read ``a.b.0.c`` style paths from nested dicts/lists."""
    current = data
    for part in split_path(path):
        if isinstance(current, Mapping):
            if part not in current:
                return _missing(path, default)
            current = current[part]
        elif isinstance(current, list | tuple):
            try:
                current = current[int(part)]
            except (ValueError, IndexError):
                return _missing(path, default)
        else:
            return _missing(path, default)
    return current


def _missing(path: str, default: Any) -> Any:
    if default is _MISSING:
        raise PathNotFoundError(path)
    return default


def set_path(data: Any, path: str, value: Any) -> None:
    """Assign ``value`` at an existing dotted path (used by chaos injection)."""
    parts = split_path(path)
    if not parts:
        raise PathNotFoundError(path)
    parent = get_path(data, PATH_SEPARATOR.join(parts[:-1])) if len(parts) > 1 else data
    last = parts[-1]
    if isinstance(parent, dict):
        if last not in parent:
            raise PathNotFoundError(path)
        parent[last] = value
    elif isinstance(parent, list):
        try:
            parent[int(last)] = value
        except (ValueError, IndexError) as exc:
            raise PathNotFoundError(path) from exc
    else:
        raise PathNotFoundError(path)


def is_scalar(value: Any) -> bool:
    return value is None or isinstance(value, str | int | float | bool)


def iter_leaves(data: Any, prefix: str = "") -> Iterator[tuple[str, Any]]:
    """Yield ``(path, value)`` for every scalar leaf of a nested structure."""
    if isinstance(data, Mapping):
        for key, value in data.items():
            yield from iter_leaves(value, f"{prefix}{PATH_SEPARATOR}{key}" if prefix else str(key))
    elif isinstance(data, list | tuple):
        for index, value in enumerate(data):
            yield from iter_leaves(value, f"{prefix}{PATH_SEPARATOR}{index}" if prefix else str(index))
    else:
        yield prefix, data


def flatten(data: Mapping[str, Any]) -> dict[str, Any]:
    """Flatten a payload into ``dotted.path -> value`` columns (CSV friendly).

    Lists that only contain scalars (or are empty) become a single JSON cell so the
    column set stays stable even when the list length changes between payloads.
    """
    out: dict[str, Any] = {}
    _flatten_into(data, "", out)
    return out


def _flatten_into(value: Any, prefix: str, out: dict[str, Any]) -> None:
    if isinstance(value, Mapping):
        if not value and prefix:
            out[prefix] = "{}"
            return
        for key, child in value.items():
            _flatten_into(child, f"{prefix}{PATH_SEPARATOR}{key}" if prefix else str(key), out)
    elif isinstance(value, list | tuple):
        if all(is_scalar(item) for item in value):
            out[prefix] = json.dumps(list(value), default=json_default)
            return
        for index, child in enumerate(value):
            _flatten_into(child, f"{prefix}{PATH_SEPARATOR}{index}", out)
    else:
        out[prefix] = value


def json_default(value: Any) -> Any:
    """``json.dumps`` fallback for datetimes, sets and other non-JSON types."""
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, set | frozenset | tuple):
        return list(value)
    return str(value)


def dumps(value: Any, *, pretty: bool = False) -> str:
    if pretty:
        return json.dumps(value, default=json_default, indent=2)
    return json.dumps(value, default=json_default, separators=(",", ":"))


def to_number(value: Any) -> float | None:
    """Coerce ints/floats/numeric strings to float; ``None`` when not numeric.

    Booleans are deliberately *not* numbers so ``True > 0`` style rules cannot fire.
    """
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int | float):
        return None if isinstance(value, float) and math.isnan(value) else float(value)
    if isinstance(value, str):
        try:
            number = float(value.strip())
        except ValueError:
            return None
        return None if math.isnan(number) else number
    return None


def utcnow() -> datetime:
    return datetime.now(UTC)


def isoformat_z(moment: datetime, *, milliseconds: bool = False) -> str:
    moment = moment.astimezone(UTC)
    text = moment.isoformat(timespec="milliseconds" if milliseconds else "seconds")
    return text.replace("+00:00", "Z")


def slugify(text: str) -> str:
    return _SLUG.sub("-", text.lower()).strip("-") or "run"


def new_run_id(domain: str, moment: datetime | None = None) -> str:
    moment = moment or utcnow()
    return f"{slugify(domain)}-{moment:%Y%m%d-%H%M%S}-{secrets.token_hex(2)}"


def ensure_safe_filename(name: str) -> str:
    """Reject anything that could escape the run directory (``..``, separators...)."""
    if not _SAFE_FILENAME.match(name) or ".." in name:
        raise ValueError(f"Invalid file name {name!r}: use letters, digits, '.', '_' or '-' (no paths).")
    return name


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in metres between two WGS-84 points."""
    radius = 6_371_008.8
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lambda = math.radians(lon2 - lon1)
    a = math.sin(d_phi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2) ** 2
    return 2 * radius * math.asin(min(1.0, math.sqrt(a)))


def deep_merge(base: Mapping[str, Any], patch: Mapping[str, Any]) -> dict[str, Any]:
    """Recursively merge ``patch`` into a copy of ``base``."""
    merged: dict[str, Any] = dict(base)
    for key, value in patch.items():
        if isinstance(value, Mapping) and isinstance(merged.get(key), Mapping):
            merged[key] = deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged
