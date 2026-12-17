"""Compile a :class:`DomainSchema` into per-device payload builders.

Compilation happens once per run: every ``$gen`` spec is validated, overrides are merged,
alert-rule fields are resolved and a short *probe build* proves the schema can actually
produce payloads. Each simulated device then gets its own :class:`DeviceBuilder` holding
stateful generators (that is where ``inc``/``dec``/``stale`` remember their last value).
"""

from __future__ import annotations

import random
from collections import ChainMap
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from pydantic import ValidationError

from telemetry_sim.expressions import RESERVED_NAMES
from telemetry_sim.generators import (
    MEASUREMENT_GENERATORS,
    BaseSpec,
    DeviceContext,
    Generator,
    GeneratorSpecError,
    TickContext,
    build_generator,
    format_validation_error,
    is_profile_ref,
    parse_spec,
)
from telemetry_sim.generators.identity import ConstSpec
from telemetry_sim.schema import AlertRuleSpec, DomainSchema
from telemetry_sim.utils import PATH_SEPARATOR, utcnow

BUILTIN_NAMES = frozenset({"seq", "n", "dt", "t", "device_index", "device_id", "profile"})
LEAF, LITERAL, DICT, LIST = "leaf", "literal", "dict", "list"


class SchemaError(ValueError):
    """A schema - or a run's overrides / timeline / alert overrides - is invalid."""


@dataclass(slots=True, eq=False)
class Node:
    path: str
    kind: str
    spec: BaseSpec | None = None
    value: Any = None
    children: list[tuple[str, Node]] = field(default_factory=list)


@dataclass(slots=True, frozen=True)
class Patch:
    """A validated change to one field (from a run override or a timeline event)."""

    target: str
    kind: str  # "node" | "var"
    key: str  # node path or variable name
    spec: BaseSpec
    keep_state: bool


def _join(path: str, key: str) -> str:
    return f"{path}{PATH_SEPARATOR}{key}" if path else key


def compile_node(raw: Any, path: str) -> Node:
    if isinstance(raw, dict):
        if "$gen" in raw:
            return Node(path, LEAF, spec=parse_spec(raw, path or "(root)"))
        children: list[tuple[str, Node]] = []
        for key, value in raw.items():
            where = _join(path, str(key))
            if not isinstance(key, str) or not key:
                raise SchemaError(f"{path or '(root)'}: keys must be non-empty strings")
            if PATH_SEPARATOR in key:
                raise SchemaError(f"{where}: keys may not contain '.' (it is the path separator)")
            if key.startswith("$"):
                raise SchemaError(f"{where}: keys starting with '$' are reserved")
            children.append((key, compile_node(value, where)))
        return Node(path, DICT, children=children)
    if isinstance(raw, list):
        return Node(
            path,
            LIST,
            children=[(str(i), compile_node(value, _join(path, str(i)))) for i, value in enumerate(raw)],
        )
    if is_profile_ref(raw):
        return Node(path, LEAF, spec=ConstSpec.model_validate({"$gen": "const", "value": raw}))
    return Node(path, LITERAL, value=raw)


class CompiledSchema:
    def __init__(
        self,
        schema: DomainSchema,
        *,
        overrides: Mapping[str, Any] | None = None,
        profiles: list[dict[str, Any]] | None = None,
        alert_overrides: Mapping[str, Mapping[str, Any]] | None = None,
        extra_alerts: list[AlertRuleSpec] | None = None,
        probe: bool = True,
    ) -> None:
        self.schema = schema
        self.profiles: list[dict[str, Any]] = [
            dict(p) for p in (profiles if profiles is not None else schema.profiles)
        ]
        try:
            self.variables: dict[str, BaseSpec] = {
                name: self._variable_spec(name, raw) for name, raw in schema.variables.items()
            }
            if not isinstance(schema.payload, dict) or not schema.payload:
                raise SchemaError("'payload' must be a non-empty JSON object")
            self.root = compile_node(schema.payload, "")
        except GeneratorSpecError as exc:
            raise SchemaError(f"schema '{schema.domain}': {exc}") from None
        self._reindex()
        for target, value in (overrides or {}).items():
            self.apply_override(target, value)
        self.rules: list[AlertRuleSpec] = self._merge_rules(alert_overrides or {}, extra_alerts or [])
        from telemetry_sim.alerts import compile_rules  # local import: alerts depends on builder types

        self.compiled_rules = compile_rules(self.rules, self.resolve_payload_path)
        if probe:
            self.probe()

    # ------------------------------------------------------------------ indexing
    def _variable_spec(self, name: str, raw: Any) -> BaseSpec:
        self._check_name(name, f"variables.{name}")
        if isinstance(raw, Mapping) and "$gen" in raw:
            spec = parse_spec(raw, f"variables.{name}")
        else:
            spec = ConstSpec.model_validate({"$gen": "const", "value": raw})
        return spec.model_copy(update={"alias": name})

    @staticmethod
    def _check_name(name: str, where: str) -> None:
        if not name.isidentifier():
            raise SchemaError(f"{where}: alias {name!r} must be a valid identifier (letters, digits, _)")
        if name in RESERVED_NAMES or name in BUILTIN_NAMES:
            raise SchemaError(f"{where}: alias {name!r} is reserved")

    def _reindex(self) -> None:
        self.nodes: dict[str, Node] = {}
        self.alias_paths: dict[str, str] = {}
        stack = [self.root]
        while stack:
            node = stack.pop()
            self.nodes[node.path] = node
            if node.kind == LEAF and node.spec is not None and node.spec.alias:
                alias = node.spec.alias
                self._check_name(alias, node.path)
                if alias in self.alias_paths or alias in self.variables:
                    raise SchemaError(f"{node.path}: alias {alias!r} is used more than once")
                self.alias_paths[alias] = node.path
            stack.extend(child for _, child in reversed(node.children))
        # Keep aliases in document order (nice for console summaries).
        order = {path: index for index, path in enumerate(self._document_order())}
        self.alias_paths = dict(sorted(self.alias_paths.items(), key=lambda item: order[item[1]]))

    def _document_order(self) -> Iterator[str]:
        def walk(node: Node) -> Iterator[str]:
            yield node.path
            for _, child in node.children:
                yield from walk(child)

        return walk(self.root)

    def leaves(self) -> Iterator[tuple[str, Node]]:
        for path in self._document_order():
            node = self.nodes[path]
            if node.kind == LEAF:
                yield path, node

    @property
    def measurement_paths(self) -> list[str]:
        return [path for path, node in self.leaves() if node.spec and node.spec.gen in MEASUREMENT_GENERATORS]

    @property
    def signal_aliases(self) -> dict[str, str]:
        """Aliases of measurement fields, used for compact console summaries."""
        measurements = set(self.measurement_paths)
        return {alias: path for alias, path in self.alias_paths.items() if path in measurements}

    # ----------------------------------------------------------------- targeting
    def resolve_target(self, target: str) -> tuple[str, str]:
        if target in self.variables:
            return "var", target
        if target in self.alias_paths:
            return "node", self.alias_paths[target]
        if target and target in self.nodes:
            return "node", target
        aliases = ", ".join(list(self.alias_paths) + list(self.variables)) or "(none)"
        raise SchemaError(f"unknown field {target!r}: use a dotted payload path or an alias ({aliases})")

    def resolve_payload_path(self, field_ref: str) -> str:
        """Resolve an alert-rule field (alias or dotted path) to a payload path."""
        if field_ref in self.alias_paths:
            return self.alias_paths[field_ref]
        if field_ref in self.variables:
            raise SchemaError(
                f"alert field {field_ref!r} is a variable (not part of the payload); "
                "alerts must use payload fields because that is what your application receives"
            )
        if field_ref in self.nodes and field_ref:
            return field_ref
        parts = field_ref.split(PATH_SEPARATOR)
        for cut in range(len(parts) - 1, 0, -1):  # allow paths below a generated (dynamic) leaf
            ancestor = self.nodes.get(PATH_SEPARATOR.join(parts[:cut]))
            if ancestor is not None:
                if ancestor.kind == LEAF:
                    return field_ref
                break
        raise SchemaError(f"alert field {field_ref!r} does not exist in the payload")

    def build_patch(self, target: str, value: Any) -> Patch:
        kind, key = self.resolve_target(target)
        current: BaseSpec | None = self.variables[key] if kind == "var" else self.nodes[key].spec
        old_alias = current.alias if current is not None else None
        if isinstance(value, Mapping) and "$gen" in value:
            raw = dict(value)
            if "as" not in raw and old_alias:
                raw["as"] = old_alias
            keep_state = "start" not in raw and current is not None and current.gen == raw.get("$gen")
        elif isinstance(value, Mapping):
            if current is None or (kind == "node" and self.nodes[key].kind != LEAF):
                raise SchemaError(f"{target}: is not a generated field - provide a full spec with '$gen'")
            raw = {**current.raw(), **value}
            keep_state = "start" not in value
        else:
            raw = {"$gen": "const", "value": value}
            if old_alias:
                raw["as"] = old_alias
            keep_state = False
        try:
            spec = parse_spec(raw, target)
        except GeneratorSpecError as exc:
            raise SchemaError(str(exc)) from None
        if kind == "var":
            spec = spec.model_copy(update={"alias": key})
        return Patch(target=target, kind=kind, key=key, spec=spec, keep_state=keep_state)

    def apply_override(self, target: str, value: Any) -> None:
        patch = self.build_patch(target, value)
        if patch.kind == "var":
            self.variables[patch.key] = patch.spec
            return
        node = self.nodes[patch.key]
        node.kind, node.spec, node.value, node.children = LEAF, patch.spec, None, []
        self._reindex()

    # --------------------------------------------------------------------- rules
    def _merge_rules(
        self, alert_overrides: Mapping[str, Mapping[str, Any]], extra: list[AlertRuleSpec]
    ) -> list[AlertRuleSpec]:
        by_id = {rule.id: rule for rule in self.schema.alerts}
        unknown = sorted(set(alert_overrides) - set(by_id))
        if unknown:
            raise SchemaError(f"alert_overrides reference unknown rules: {', '.join(unknown)}")
        rules: list[AlertRuleSpec] = []
        for rule in self.schema.alerts:
            if rule.id in alert_overrides:
                merged = {**rule.model_dump(exclude_none=True), **alert_overrides[rule.id]}
                try:
                    rule = AlertRuleSpec.model_validate(merged)
                except ValidationError as exc:
                    raise SchemaError(f"alert_overrides.{rule.id}: {format_validation_error(exc)}") from None
            if rule.enabled:
                rules.append(rule)
        for rule in extra:
            if rule.id in by_id:
                raise SchemaError(f"extra alert {rule.id!r} clashes with a schema rule; use alert_overrides")
            rules.append(rule)
        return rules

    # ------------------------------------------------------------------- devices
    def make_device_id(self, index: int, rng: random.Random, profile: Mapping[str, Any]) -> str:
        template = self.schema.device_id
        if isinstance(template, dict):
            return self._generated_device_id(template, index, rng, profile)

        class _Mapping(dict):  # computes random placeholders lazily, so unused ones cost nothing
            def __missing__(self, key: str) -> str:
                if key == "hex6":
                    return f"{rng.getrandbits(24):06x}"
                if key == "hex8":
                    return f"{rng.getrandbits(32):08x}"
                raise KeyError(key)

        mapping = _Mapping({k: v for k, v in profile.items() if isinstance(k, str)})
        mapping.update(index=index + 1, index0=index, domain=self.schema.domain)
        try:
            return template.format_map(mapping)
        except KeyError as exc:
            raise SchemaError(
                f"device_id template {template!r} uses unknown placeholder {exc}; "
                f"profile keys: {', '.join(sorted(map(str, profile))) or '(none)'}"
            ) from None

    def _generated_device_id(
        self, raw: Mapping[str, Any], index: int, rng: random.Random, profile: Mapping[str, Any]
    ) -> str:
        context = DeviceContext(
            index=index,
            device_id="",
            profile=profile,
            rng=rng,
            domain=self.schema.domain,
            locale=self.schema.locale,
        )
        try:
            generator = build_generator(parse_spec(raw, "device_id"), context, "device_id")
            tick = TickContext(n=0, seq=1, dt=0.0, t=0.0, now=utcnow(), values={}, prev=None, scope={})
            return str(generator.render(generator.next(tick)))
        except GeneratorSpecError as exc:
            raise SchemaError(str(exc)) from None

    def profile_for(self, index: int) -> dict[str, Any]:
        return self.profiles[index % len(self.profiles)] if self.profiles else {}

    def probe(self, payloads: int = 3) -> None:
        """Build a few payloads with a throw-away device to surface errors early."""
        rng = random.Random("probe")
        profile = self.profile_for(0)
        try:
            device = DeviceContext(
                index=0,
                device_id=self.make_device_id(0, rng, profile),
                profile=profile,
                rng=rng,
                run_id="probe",
                domain=self.schema.domain,
                locale=self.schema.locale,
            )
            builder = DeviceBuilder(self, device)
            now = utcnow()
            for n in range(payloads):
                builder.build(
                    n=n, seq=n + 1, dt=self.schema.default_tick, t=n * self.schema.default_tick, now=now
                )
        except GeneratorSpecError as exc:
            raise SchemaError(f"schema '{self.schema.domain}' failed a test build: {exc}") from None


class DeviceBuilder:
    """Stateful payload factory for one simulated device."""

    __slots__ = ("compiled", "device", "_vars", "_gens", "prev", "_builtins")

    def __init__(self, compiled: CompiledSchema, device: DeviceContext) -> None:
        self.compiled = compiled
        self.device = device
        self._vars: dict[str, Generator] = {
            name: build_generator(spec, device, f"variables.{name}")
            for name, spec in compiled.variables.items()
        }
        self._gens: dict[str, Generator] = {
            path: build_generator(node.spec, device, path)  # type: ignore[arg-type]
            for path, node in compiled.leaves()
        }
        self.prev: dict[str, Any] | None = None
        self._builtins = {
            "device_index": device.index,
            "device_id": device.device_id,
            "profile": device.profile,
        }

    def build(
        self, *, n: int, seq: int, dt: float, t: float, now: datetime
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        values: dict[str, Any] = {}
        scope = ChainMap(values, {"seq": seq, "n": n, "dt": dt, "t": t}, self._builtins)
        tick = TickContext(n=n, seq=seq, dt=dt, t=t, now=now, values=values, prev=self.prev, scope=scope)
        for name, generator in self._vars.items():
            values[name] = generator.next(tick)
        payload = self._render(self.compiled.root, tick)
        self.prev = values
        return payload, values

    def _render(self, node: Node, tick: TickContext) -> Any:
        generator = self._gens.get(node.path)
        if generator is not None:
            value = generator.next(tick)
            alias = generator.spec.alias
            if alias:
                tick.values[alias] = value
            return generator.render(value)
        if node.kind == LITERAL:
            return node.value
        if node.kind == DICT:
            return {key: self._render(child, tick) for key, child in node.children}
        return [self._render(child, tick) for _, child in node.children]

    def apply(self, patch: Patch) -> None:
        """Swap one field's generator mid-run (timeline events)."""
        table = self._vars if patch.kind == "var" else self._gens
        old = table.get(patch.key)
        new = build_generator(patch.spec, self.device, patch.target)
        if patch.keep_state and old is not None:
            new.carry_over(old)
        table[patch.key] = new
