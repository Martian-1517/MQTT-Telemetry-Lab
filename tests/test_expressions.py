from __future__ import annotations

import random

import pytest

from telemetry_sim.expressions import Expression, ExpressionError, random_functions


def evaluate(source, scope=None, prev=None, rng_seed=None):
    functions = random_functions(random.Random(rng_seed)) if rng_seed is not None else None
    return Expression(source).evaluate(scope or {}, prev, functions)


def test_arithmetic_functions_and_conditionals():
    assert evaluate("a * 2 + 1", {"a": 3}) == 7
    assert evaluate("clamp(x, 0, 10)", {"x": 12}) == 10
    assert evaluate("round(3.14159, 2)") == 3.14
    assert evaluate("'hot' if t > 30 else 'ok'", {"t": 31}) == "hot"
    assert evaluate("s in ('a', 'b') and not flag", {"s": "a", "flag": False}) is True


def test_prev_values():
    assert evaluate("prev.odometer + speed * dt / 3600", {"speed": 36, "dt": 100}, {"odometer": 10}) == 11
    assert evaluate("prev['x'] * 2", {}, {"x": 4}) == 8
    with pytest.raises(ExpressionError, match="first payload"):
        evaluate("prev.x + 1")


def test_random_helpers_are_seeded():
    assert evaluate("uniform(0, 1)", rng_seed=1) == evaluate("uniform(0, 1)", rng_seed=1)
    assert evaluate("pick('a', 'b', 'c')", rng_seed=2) in {"a", "b", "c"}


@pytest.mark.parametrize(
    "source",
    [
        "__import__('os').system('echo hi')",
        "a.__class__",
        "(lambda: 1)()",
        "[x for x in range(3)]",
        "round(x=1)",
        "open('file')",
        "x[1:2]",
    ],
)
def test_unsafe_syntax_is_rejected(source):
    with pytest.raises(ExpressionError):
        Expression(source)


@pytest.mark.parametrize(
    ("source", "message"),
    [
        ("2 ** 1000", "exponent"),
        ("1 / 0", "division by zero"),
        ("'a' * 3", "strings"),
        ("missing + 1", "unknown name 'missing'"),
    ],
)
def test_runtime_guards(source, message):
    with pytest.raises(ExpressionError, match=message):
        evaluate(source)
