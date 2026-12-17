"""The alert oracle: computes the alerts a correct application *should* raise.

Rules are evaluated per device, in payload order, against the payload exactly as it is
delivered (after chaos injection), because that is all your application can see. Every
fired rule becomes an :class:`ExpectedAlert`; later, ``verify`` compares those against
the alerts your application actually raised.
"""

from __future__ import annotations

import operator
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field
from typing import Any

from telemetry_sim.generators import DeviceContext, GeneratorSpecError
from telemetry_sim.schema import GEOFENCE_OPS, AlertRuleSpec, ConditionSpec
from telemetry_sim.utils import dumps, get_path, haversine_m, to_number

_NUMERIC_OPS: dict[str, Callable[[float, float], bool]] = {
    ">": operator.gt,
    ">=": operator.ge,
    "<": operator.lt,
    "<=": operator.le,
}


@dataclass(slots=True)
class ExpectedAlert:
    run_id: str
    rule_id: str
    severity: str
    device_id: str
    device_index: int
    seq: int
    timestamp: str | None
    message_id: str | None
    field: str
    value: Any
    threshold: Any
    message: str

    @property
    def alert_key(self) -> str:
        return f"{self.device_id}|{self.rule_id}|{self.seq}"

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["alert_key"] = self.alert_key
        return data


@dataclass(slots=True, frozen=True)
class CompiledCondition:
    field: str
    op: str
    value: Any
    value_field: str | None
    of: str
    lon_field: str | None
    center: tuple[Any, Any] | None
    radius_m: Any


@dataclass(slots=True, frozen=True)
class CompiledRule:
    spec: AlertRuleSpec
    combinator: str
    conditions: tuple[CompiledCondition, ...]


def compile_rules(rules: list[AlertRuleSpec], resolve_path: Callable[[str], str]) -> list[CompiledRule]:
    """Resolve aliases to payload paths once, so evaluation is a cheap path lookup."""
    compiled: list[CompiledRule] = []
    for rule in rules:
        combinator, conditions = rule.conditions()
        compiled.append(
            CompiledRule(
                spec=rule,
                combinator=combinator,
                conditions=tuple(_compile_condition(cond, resolve_path) for cond in conditions),
            )
        )
    return compiled


def _compile_condition(cond: ConditionSpec, resolve_path: Callable[[str], str]) -> CompiledCondition:
    return CompiledCondition(
        field=resolve_path(cond.field),
        op=cond.op,
        value=cond.value,
        value_field=resolve_path(cond.value_field) if cond.value_field else None,
        of=cond.of,
        lon_field=resolve_path(cond.lon_field) if cond.lon_field else None,
        center=tuple(cond.center) if cond.center else None,  # type: ignore[arg-type]
        radius_m=cond.radius_m,
    )


def values_equal(left: Any, right: Any) -> bool:
    """Equality that treats ``"10.00"`` and ``10`` as equal but keeps strings as strings."""
    if isinstance(left, str) and isinstance(right, str):
        return left == right
    left_num, right_num = to_number(left), to_number(right)
    if left_num is not None and right_num is not None:
        return left_num == right_num
    return left == right


def compare(op: str, left: Any, right: Any) -> bool | None:
    """Evaluate one operator. ``None`` means *unknown* (e.g. non-numeric data)."""
    if op in _NUMERIC_OPS:
        left_num, right_num = to_number(left), to_number(right)
        if left_num is None or right_num is None:
            return None
        return _NUMERIC_OPS[op](left_num, right_num)
    if op in ("==", "!="):
        equal = values_equal(left, right)
        return equal if op == "==" else not equal
    if op in ("in", "not_in"):
        options = right if isinstance(right, list | tuple) else [right]
        found = any(values_equal(left, option) for option in options)
        return found if op == "in" else not found
    if op in ("between", "outside"):
        if not isinstance(right, list | tuple) or len(right) != 2:
            return None
        value, low, high = to_number(left), to_number(right[0]), to_number(right[1])
        if value is None or low is None or high is None:
            return None
        inside = low <= value <= high
        return inside if op == "between" else not inside
    if op in ("contains", "not_contains"):
        if isinstance(left, list | tuple):
            found = any(values_equal(item, right) for item in left)
        elif isinstance(left, str):
            found = str(right) in left
        else:
            return None
        return found if op == "contains" else not found
    if op in ("empty", "not_empty"):
        if not isinstance(left, list | tuple | dict | str):
            return None
        empty = len(left) == 0
        return empty if op == "empty" else not empty
    raise ValueError(f"unsupported operator {op!r}")  # pragma: no cover - guarded by the schema


@dataclass(slots=True)
class _RuleState:
    active: bool = False
    streak: int = 0
    previous: list[float | None] = field(default_factory=list)


class _SafeFormat(dict):
    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


class AlertEvaluator:
    """Stateful, per-device evaluation of a schema's alert rules."""

    def __init__(self, rules: list[CompiledRule], device: DeviceContext, run_id: str) -> None:
        self._device = device
        self._run_id = run_id
        try:
            self._rules = [self._resolve_profile_refs(rule) for rule in rules]
        except GeneratorSpecError as exc:
            raise GeneratorSpecError(f"alert rules: {exc}") from None
        self._state = [_RuleState(previous=[None] * len(rule.conditions)) for rule in self._rules]

    def _resolve_profile_refs(self, rule: CompiledRule) -> CompiledRule:
        resolve = self._device.resolve
        conditions = tuple(
            CompiledCondition(
                field=cond.field,
                op=cond.op,
                value=resolve(cond.value),
                value_field=cond.value_field,
                of=cond.of,
                lon_field=cond.lon_field,
                center=tuple(resolve(list(cond.center))) if cond.center else None,  # type: ignore[arg-type]
                radius_m=resolve(cond.radius_m),
            )
            for cond in rule.conditions
        )
        return CompiledRule(spec=rule.spec, combinator=rule.combinator, conditions=conditions)

    def evaluate(
        self, payload: Mapping[str, Any], *, seq: int, timestamp: str | None, message_id: str | None
    ) -> list[ExpectedAlert]:
        fired: list[ExpectedAlert] = []
        for rule, state in zip(self._rules, self._state, strict=True):
            observations = [self._check(cond, payload, state, i) for i, cond in enumerate(rule.conditions)]
            results = [result for result, _, _ in observations]
            if rule.combinator == "all":
                outcome = False if False in results else (None if None in results else True)
            else:
                outcome = True if True in results else (None if None in results else False)
            if outcome is None:
                continue  # unknown (missing / null data) - keep the state as it was
            state.streak = state.streak + 1 if outcome else 0
            triggered = state.streak >= rule.spec.consecutive
            emit = False
            if rule.spec.trigger == "level":
                emit = triggered
            elif triggered and not state.active:
                state.active = emit = True
            elif not outcome:
                state.active = False
            if emit:
                _, observed, threshold = observations[0]
                fired.append(
                    self._make_alert(
                        rule, rule.conditions[0], observed, threshold, seq, timestamp, message_id
                    )
                )
        return fired

    def _check(
        self, cond: CompiledCondition, payload: Mapping[str, Any], state: _RuleState, index: int
    ) -> tuple[bool | None, Any, Any]:
        value = get_path(payload, cond.field, None)
        if cond.op in GEOFENCE_OPS:
            lat = to_number(value)
            lon = to_number(get_path(payload, cond.lon_field, None)) if cond.lon_field else None
            center = cond.center or (None, None)
            c_lat, c_lon, radius = to_number(center[0]), to_number(center[1]), to_number(cond.radius_m)
            if None in (lat, lon, c_lat, c_lon, radius):
                return None, value, cond.radius_m
            distance = haversine_m(lat, lon, c_lat, c_lon)  # type: ignore[arg-type]
            outside = distance > radius  # type: ignore[operator]
            return (outside if cond.op == "outside_geofence" else not outside), round(distance, 1), radius
        if value is None:
            return None, None, cond.value
        subject = value
        if cond.of != "value":
            current = to_number(value)
            previous = state.previous[index]
            state.previous[index] = current
            if current is None or previous is None:
                return None, value, cond.value
            subject = current - previous if cond.of == "delta" else abs(current - previous)
            subject = round(subject, 6)
        threshold = get_path(payload, cond.value_field, None) if cond.value_field else cond.value
        if cond.value_field and threshold is None:
            return None, subject, None
        return compare(cond.op, subject, threshold), subject, threshold

    def _make_alert(
        self,
        rule: CompiledRule,
        cond: CompiledCondition,
        observed: Any,
        threshold: Any,
        seq: int,
        timestamp: str | None,
        message_id: str | None,
    ) -> ExpectedAlert:
        spec = rule.spec
        context = _SafeFormat(
            value=dumps(observed) if isinstance(observed, list | dict) else observed,
            threshold=threshold,
            device_id=self._device.device_id,
            field=cond.field,
            rule_id=spec.id,
            seq=seq,
            severity=spec.severity,
        )
        default = f"{spec.id}: {cond.field} {cond.op} {threshold} (observed {observed})"
        try:
            message = spec.message.format_map(context) if spec.message else default
        except (ValueError, TypeError, IndexError):
            message = spec.message or default
        return ExpectedAlert(
            run_id=self._run_id,
            rule_id=spec.id,
            severity=spec.severity,
            device_id=self._device.device_id,
            device_index=self._device.index,
            seq=seq,
            timestamp=timestamp,
            message_id=message_id,
            field=cond.field,
            value=observed,
            threshold=threshold,
            message=message,
        )
