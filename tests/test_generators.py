from __future__ import annotations

import pytest

from conftest import generate
from telemetry_sim.generators import GeneratorSpecError, parse_spec


@pytest.mark.parametrize(
    ("spec", "expected"),
    [
        ({"$gen": "float", "mode": "inc", "start": 10, "step": 2}, [10, 12, 14, 16]),
        ({"$gen": "float", "mode": "dec", "start": 10, "step": 2.5}, [10, 7.5, 5, 2.5]),
        ({"$gen": "int", "mode": "stale", "start": 42}, [42, 42, 42, 42]),
    ],
)
def test_inc_dec_stale(spec, expected):
    assert generate(spec, 4) == expected


@pytest.mark.parametrize(
    ("policy", "expected"),
    [
        ("clamp", [8, 9, 10, 10, 10]),
        ("wrap", [8, 9, 10, 1, 2]),
        ("bounce", [8, 9, 10, 9, 8]),
        ("reset", [8, 9, 10, 8, 9]),
    ],
)
def test_on_limit_policies(policy, expected):
    spec = {"$gen": "int", "mode": "inc", "start": 8, "step": 1, "min": 0, "max": 10, "on_limit": policy}
    assert generate(spec, 5) == expected


def test_walk_and_random_respect_bounds():
    walk = generate({"$gen": "float", "mode": "walk", "start": 5, "step": 3, "min": 0, "max": 10}, 300)
    rand = generate({"$gen": "float", "mode": "random", "min": -2, "max": 2}, 300)
    assert all(0 <= v <= 10 for v in walk)
    assert all(-2 <= v <= 2 for v in rand)
    assert len(set(walk)) > 50  # it actually moves


def test_sine_completes_a_cycle():
    assert generate({"$gen": "float", "mode": "sine", "start": 0, "amplitude": 10, "cycle": 4}, 5) == [
        0.0,
        10.0,
        0.0,
        -10.0,
        0.0,
    ]


def test_step_and_start_ranges():
    values = generate(
        {"$gen": "float", "mode": "inc", "start": [100, 110], "step": [1, 2], "precision": 6}, 20
    )
    assert 100 <= values[0] <= 110
    assert all(1 <= b - a <= 2 for a, b in zip(values, values[1:], strict=False))


def test_as_string_and_profile_reference():
    assert generate(
        {"$gen": "float", "start": "$profile.base", "precision": 2, "as_string": True}, 2, {"base": 12.5}
    ) == [
        "12.50",
        "12.50",
    ]
    with pytest.raises(GeneratorSpecError, match="profile has no key 'base'"):
        generate({"$gen": "float", "start": "$profile.base"}, 1)


def test_categorical_generators():
    assert generate({"$gen": "choice", "values": ["a", "b", "c"], "mode": "cycle"}, 4) == ["a", "b", "c", "a"]
    assert len(set(generate({"$gen": "choice", "values": list(range(50)), "mode": "stale"}, 10))) == 1
    assert generate({"$gen": "bool", "mode": "toggle", "start": True, "every": 2}, 5) == [
        True,
        True,
        False,
        False,
        True,
    ]


def test_identity_generators_are_seeded():
    first = generate({"$gen": "uuid", "prefix": "urn:uuid:"}, 3)
    assert first == generate({"$gen": "uuid", "prefix": "urn:uuid:"}, 3)
    assert all(v.startswith("urn:uuid:") for v in first) and len(set(first)) == 3
    assert generate({"$gen": "template", "value": "{device_id}-{seq:03d}"}, 2) == ["dev-1-001", "dev-1-002"]
    assert generate({"$gen": "timestamp", "format": "epoch", "offset_s": 60}, 2) == [1767225660, 1767225660]
    assert generate({"$gen": "timestamp"}, 1) == ["2026-01-01T00:00:00Z"]


@pytest.mark.parametrize(
    ("spec", "message"),
    [
        ({"$gen": "nope"}, "unknown generator"),
        ({"$gen": "float", "mode": "random", "min": 0}, "needs both 'min' and 'max'"),
        ({"$gen": "float", "mode": "inc", "stpe": 1}, "stpe"),
        ({"$gen": "float", "mode": "sine"}, "needs 'cycle'"),
        ({"$gen": "template", "value": "{device_id.__class__}"}, "plain name"),
        ({"$gen": "expr", "expr": "__import__('os')"}, "unsupported function"),
    ],
)
def test_invalid_specs_are_rejected(spec, message):
    with pytest.raises(GeneratorSpecError, match=message):
        parse_spec(spec)


def test_faker_method_is_validated():
    with pytest.raises(GeneratorSpecError, match="no method"):
        generate({"$gen": "faker", "method": "definitely_not_a_provider"}, 1)
    names = generate({"$gen": "faker", "method": "company", "mode": "stale"}, 3)
    assert len(set(names)) == 1
