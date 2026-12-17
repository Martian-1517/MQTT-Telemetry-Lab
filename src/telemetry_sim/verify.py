"""Verification: compare the alerts your application raised with the expected ones.

Matching key is ``(rule_id, device_id)`` plus, in order of preference, the payload's
``message_id``, its ``seq`` (within ``seq_tolerance``) or simply the next unmatched alert.
The report gives precision / recall / F1, detection delay and a PASS/FAIL verdict.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from telemetry_sim.alerts import ExpectedAlert
from telemetry_sim.schema import SEVERITY_RANK


class ReportedAlert(BaseModel):
    """An alert raised by the application under test."""

    model_config = ConfigDict(extra="allow")

    rule_id: str
    device_id: str
    seq: int | None = None
    message_id: str | None = None


class VerifyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reported: list[ReportedAlert] = Field(default_factory=list)
    seq_tolerance: int = Field(
        default=0, ge=0, description="Accept an alert raised up to N payloads away from the expected one."
    )
    rule_aliases: dict[str, str] = Field(
        default_factory=dict, description="Map your application's rule names to simulator rule ids."
    )
    ignore_rules: list[str] = Field(default_factory=list)
    min_severity: Literal["info", "warning", "critical"] = "info"


def _ratio(numerator: int, denominator: int, empty: float) -> float:
    return round(numerator / denominator, 4) if denominator else empty


def verify_alerts(expected: Iterable[ExpectedAlert], request: VerifyRequest) -> dict[str, Any]:
    floor = SEVERITY_RANK[request.min_severity]
    ignored = set(request.ignore_rules)
    candidates = sorted(
        (a for a in expected if SEVERITY_RANK.get(a.severity, 0) >= floor and a.rule_id not in ignored),
        key=lambda a: (a.device_id, a.rule_id, a.seq),
    )
    pool: dict[tuple[str, str], list[ExpectedAlert]] = defaultdict(list)
    for alert in candidates:
        pool[(alert.rule_id, alert.device_id)].append(alert)
    matched_ids: set[int] = set()
    matches: list[tuple[ExpectedAlert, ReportedAlert]] = []
    unexpected: list[ReportedAlert] = []

    for reported in request.reported:
        rule_id = request.rule_aliases.get(reported.rule_id, reported.rule_id)
        if rule_id in ignored:
            continue
        options = [a for a in pool.get((rule_id, reported.device_id), []) if id(a) not in matched_ids]
        found: ExpectedAlert | None = None
        if reported.message_id is not None:
            found = next((a for a in options if a.message_id == reported.message_id), None)
        if found is None and reported.seq is not None:
            in_window = [a for a in options if abs(a.seq - reported.seq) <= request.seq_tolerance]
            found = min(in_window, key=lambda a: abs(a.seq - reported.seq), default=None)  # type: ignore[operator]
        if found is None and reported.message_id is None and reported.seq is None and options:
            found = options[0]
        if found is None:
            unexpected.append(reported)
        else:
            matched_ids.add(id(found))
            matches.append((found, reported))

    missed = [a for a in candidates if id(a) not in matched_ids]
    delays = [r.seq - e.seq for e, r in matches if r.seq is not None]

    by_rule: dict[str, dict[str, int]] = defaultdict(
        lambda: {"expected": 0, "matched": 0, "missed": 0, "unexpected": 0}
    )
    for alert in candidates:
        by_rule[alert.rule_id]["expected"] += 1
    for alert, _ in matches:
        by_rule[alert.rule_id]["matched"] += 1
    for alert in missed:
        by_rule[alert.rule_id]["missed"] += 1
    for reported in unexpected:
        by_rule[request.rule_aliases.get(reported.rule_id, reported.rule_id)]["unexpected"] += 1

    n_expected, n_reported, n_matched = len(candidates), len(matches) + len(unexpected), len(matches)
    precision = _ratio(n_matched, n_reported, 1.0 if n_expected == 0 else 0.0)
    recall = _ratio(n_matched, n_expected, 1.0)
    f1 = round(2 * precision * recall / (precision + recall), 4) if precision + recall else 0.0
    passed = not missed and not unexpected
    return {
        "verdict": "PASS" if passed else "FAIL",
        "passed": passed,
        "expected": n_expected,
        "reported": n_reported,
        "matched": n_matched,
        "missed": len(missed),
        "unexpected": len(unexpected),
        "precision": precision,
        "recall": recall,
        "f1": f1,
        "detection_delay_payloads": {
            "mean": round(sum(delays) / len(delays), 3) if delays else None,
            "max": max(delays) if delays else None,
        },
        "by_rule": dict(sorted(by_rule.items())),
        "missed_alerts": [alert.to_dict() for alert in missed[:100]],
        "unexpected_alerts": [reported.model_dump() for reported in unexpected[:100]],
    }
