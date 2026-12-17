"""Derive a JSON Schema (draft 2020-12) *contract* for a domain's payloads.

Consumer teams can validate what they receive against it (contract testing) before a single
real device exists. Types, bounds, enums and formats come from the generator specs; the
types of derived fields (``expr``, ``const``, profile values) are inferred from samples.
"""

from __future__ import annotations

import re
from typing import Any

from telemetry_sim.builder import DICT, LIST, LITERAL, CompiledSchema, Node
from telemetry_sim.generators import BaseSpec, is_profile_ref
from telemetry_sim.utils import get_path

NUMERIC_STRING = r"^-?\d+(\.\d+)?$"
_JSON_TYPES = {bool: "boolean", int: "integer", float: "number", str: "string", list: "array", dict: "object"}


def _observed_type(values: list[Any]) -> dict[str, Any]:
    types: set[str] = set()
    for value in values:
        types.add("null" if value is None else _JSON_TYPES.get(type(value), "string"))
    if {"integer", "number"} <= types:
        types.discard("integer")
    if not types:
        return {}
    return {"type": types.pop()} if len(types) == 1 else {"type": sorted(types)}


def _bounds(spec: BaseSpec, out: dict[str, Any]) -> None:
    for name, key in (("min", "minimum"), ("max", "maximum")):
        value = getattr(spec, name, None)
        if isinstance(value, int | float) and not isinstance(value, bool):
            out[key] = value


def _leaf_schema(spec: BaseSpec, observed: list[Any]) -> dict[str, Any]:
    gen = spec.gen
    out: dict[str, Any]
    if gen in ("float", "int"):
        if getattr(spec, "as_string", False):
            out = {"type": "string", "pattern": NUMERIC_STRING}
        else:
            out = {"type": "integer" if gen == "int" else "number"}
            _bounds(spec, out)
    elif gen == "choice" and isinstance(getattr(spec, "values", None), list):
        out = {"enum": list(spec.values)}  # type: ignore[attr-defined]
    elif gen == "bool":
        out = {"type": "boolean"}
    elif gen == "uuid":
        prefix = getattr(spec, "prefix", "")
        out = (
            {"type": "string", "pattern": f"^{re.escape(prefix)}[0-9a-fA-F-]{{36}}$"}
            if prefix
            else {"type": "string", "format": "uuid"}
        )
    elif gen == "hex":
        out = {"type": "string", "pattern": f"^[0-9a-fA-F]{{{spec.length}}}$"}  # type: ignore[attr-defined]
    elif gen == "sequence":
        out = {"type": "integer"}
    elif gen in ("device_id", "template"):
        out = {"type": "string"}
    elif gen == "timestamp":
        fmt = spec.format  # type: ignore[attr-defined]
        out = {
            "iso": {"type": "string", "format": "date-time"},
            "iso_ms": {"type": "string", "format": "date-time"},
            "epoch": {"type": "integer"},
            "epoch_ms": {"type": "integer"},
            "date": {"type": "string", "format": "date"},
            "time": {"type": "string", "format": "time"},
        }[fmt]
    elif gen == "expr":
        out = _observed_type(observed)
        if getattr(spec, "as_string", False):
            out = {"type": "string", "pattern": NUMERIC_STRING}
        elif out.get("type") in ("number", "integer"):
            _bounds(spec, out)
    elif gen == "const" and not is_profile_ref(getattr(spec, "value", None)):
        out = {"const": spec.value}  # type: ignore[attr-defined]
    else:  # const with profile refs, profile, faker
        out = _observed_type(observed) or {"type": "string"}
    details = [text for text in (spec.description, f"unit: {spec.unit}" if spec.unit else None) if text]
    if details:
        out["description"] = "; ".join(details)
    if spec.unit:
        out["x-unit"] = spec.unit
    out["x-generator"] = gen + (f":{spec.mode}" if getattr(spec, "mode", None) else "")  # type: ignore[attr-defined]
    return out


def _node_schema(node: Node, samples: list[dict[str, Any]]) -> dict[str, Any]:
    if node.kind == DICT:
        properties = {key: _node_schema(child, samples) for key, child in node.children}
        return {
            "type": "object",
            "properties": properties,
            "required": list(properties),
            "additionalProperties": False,
        }
    if node.kind == LIST:
        items = [_node_schema(child, samples) for _, child in node.children]
        if not items:
            return {"type": "array"}
        return {"type": "array", "prefixItems": items, "minItems": len(items), "maxItems": len(items)}
    if node.kind == LITERAL:
        return {"const": node.value}
    observed = [get_path(sample, node.path, None) for sample in samples]
    return _leaf_schema(node.spec, observed)  # type: ignore[arg-type]


def build_contract(compiled: CompiledSchema, samples: list[dict[str, Any]]) -> dict[str, Any]:
    schema = compiled.schema
    body = _node_schema(compiled.root, samples)
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": f"urn:mqtt-telemetry-lab:{schema.domain}:{schema.version}",
        "title": schema.title,
        "description": schema.description,
        **body,
    }


def describe_fields(compiled: CompiledSchema) -> list[dict[str, Any]]:
    """Every generated field with its alias and behaviour - handy for picking override targets."""
    aliases = {path: alias for alias, path in compiled.alias_paths.items()}
    fields = []
    for path, node in compiled.leaves():
        spec = node.spec
        assert spec is not None
        entry: dict[str, Any] = {"path": path, "alias": aliases.get(path), "generator": spec.gen}
        for key in ("mode", "start", "step", "min", "max", "expr", "values", "unit", "description"):
            value = getattr(spec, key, None)
            if value is not None:
                entry[key] = value
        fields.append(entry)
    variables = [
        {
            "variable": name,
            "generator": spec.gen,
            **({"mode": spec.mode} if getattr(spec, "mode", None) else {}),
        }  # type: ignore[attr-defined]
        for name, spec in compiled.variables.items()
    ]
    return fields + variables
