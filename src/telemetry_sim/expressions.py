"""A small, safe expression language for derived signals (``"$gen": "expr"``).

Expressions are parsed with :mod:`ast` and evaluated by walking a whitelist of node
types. ``eval``/``exec`` are never used, so schemas and overrides received over HTTP
cannot execute arbitrary code.

Supported:
    * arithmetic ``+ - * / // % **``, comparisons, ``and``/``or``/``not``, ``x if c else y``
    * names of fields computed earlier in the same payload (their ``as`` alias)
    * ``prev.<alias>`` - value from the previous payload of the same device
    * built-ins: ``seq n dt t device_index``
    * math: ``abs min max round clamp sqrt sin cos tan asin acos atan atan2 radians degrees
      floor ceil exp log log10 hypot int float str bool len``
    * seeded randomness: ``uniform(a, b) gauss(mu, sigma) chance(p) randint(a, b) pick(...)``
"""

from __future__ import annotations

import ast
import math
import operator
import random
from collections.abc import Callable, Mapping
from typing import Any


class ExpressionError(ValueError):
    """Raised when an expression is invalid or cannot be evaluated."""


MAX_EXPRESSION_LENGTH = 1000
MAX_POWER_EXPONENT = 64
MAX_STRING_LENGTH = 4096


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _round(value: float, ndigits: int = 0) -> float:
    return round(value, int(ndigits))


PURE_FUNCTIONS: dict[str, Callable[..., Any]] = {
    "abs": abs,
    "min": min,
    "max": max,
    "round": _round,
    "clamp": _clamp,
    "int": int,
    "float": float,
    "str": str,
    "bool": bool,
    "len": len,
    "sqrt": math.sqrt,
    "sin": math.sin,
    "cos": math.cos,
    "tan": math.tan,
    "asin": math.asin,
    "acos": math.acos,
    "atan": math.atan,
    "atan2": math.atan2,
    "radians": math.radians,
    "degrees": math.degrees,
    "floor": math.floor,
    "ceil": math.ceil,
    "exp": math.exp,
    "log": math.log,
    "log10": math.log10,
    "hypot": math.hypot,
}
RANDOM_FUNCTION_NAMES = frozenset({"uniform", "gauss", "chance", "randint", "pick"})
CONSTANTS: dict[str, Any] = {"pi": math.pi, "e": math.e, "tau": math.tau}
RESERVED_NAMES = frozenset(PURE_FUNCTIONS) | RANDOM_FUNCTION_NAMES | frozenset(CONSTANTS) | {"prev"}


def random_functions(rng: random.Random) -> dict[str, Callable[..., Any]]:
    """Randomness helpers bound to a device's seeded RNG (keeps runs reproducible)."""

    def pick(*options: Any) -> Any:
        if len(options) == 1 and isinstance(options[0], list | tuple):
            options = tuple(options[0])
        if not options:
            raise ExpressionError("pick() needs at least one option")
        return rng.choice(options)

    return {
        "uniform": rng.uniform,
        "gauss": rng.gauss,
        "chance": lambda probability: rng.random() < probability,
        "randint": rng.randint,
        "pick": pick,
    }


_BIN_OPS: dict[type[ast.operator], Callable[[Any, Any], Any]] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}
_UNARY_OPS: dict[type[ast.unaryop], Callable[[Any], Any]] = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
    ast.Not: operator.not_,
}
_CMP_OPS: dict[type[ast.cmpop], Callable[[Any, Any], bool]] = {
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
    ast.In: lambda left, right: left in right,
    ast.NotIn: lambda left, right: left not in right,
}
_ALLOWED_NODES: tuple[type[ast.AST], ...] = (
    ast.Expression,
    ast.Constant,
    ast.Name,
    ast.Load,
    ast.BinOp,
    ast.UnaryOp,
    ast.BoolOp,
    ast.And,
    ast.Or,
    ast.Compare,
    ast.IfExp,
    ast.Call,
    ast.Attribute,
    ast.Subscript,
    ast.Tuple,
    ast.List,
    *_BIN_OPS,
    *_UNARY_OPS,
    *_CMP_OPS,
)


def _is_number(value: Any) -> bool:
    return isinstance(value, int | float)


class Expression:
    """A parsed, validated expression that can be evaluated many times."""

    __slots__ = ("source", "_body", "names", "prev_names")

    def __init__(self, source: str) -> None:
        if not isinstance(source, str) or not source.strip():
            raise ExpressionError("expression must be a non-empty string")
        if len(source) > MAX_EXPRESSION_LENGTH:
            raise ExpressionError(f"expression is longer than {MAX_EXPRESSION_LENGTH} characters")
        try:
            tree = ast.parse(source.strip(), mode="eval")
        except SyntaxError as exc:
            raise ExpressionError(f"invalid syntax in expression {source!r}: {exc.msg}") from None
        self._validate(tree, source)
        self.source = source
        self._body = tree.body
        names: set[str] = set()
        prev_names: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and node.id not in RESERVED_NAMES:
                names.add(node.id)
            elif isinstance(node, ast.Attribute):
                prev_names.add(node.attr)
        self.names = frozenset(names)
        self.prev_names = frozenset(prev_names)

    @staticmethod
    def _validate(tree: ast.AST, source: str) -> None:
        for node in ast.walk(tree):
            if not isinstance(node, _ALLOWED_NODES):
                raise ExpressionError(f"'{type(node).__name__}' is not allowed in expression {source!r}")
            if isinstance(node, ast.Call):
                if not isinstance(node.func, ast.Name) or (
                    node.func.id not in PURE_FUNCTIONS and node.func.id not in RANDOM_FUNCTION_NAMES
                ):
                    allowed = ", ".join(sorted(set(PURE_FUNCTIONS) | RANDOM_FUNCTION_NAMES))
                    raise ExpressionError(f"unsupported function call in {source!r}; allowed: {allowed}")
                if node.keywords:
                    raise ExpressionError(f"keyword arguments are not supported in {source!r}")
            elif isinstance(node, ast.Attribute):
                if not (isinstance(node.value, ast.Name) and node.value.id == "prev"):
                    raise ExpressionError(
                        f"attribute access is only allowed on 'prev' (e.g. prev.speed) in {source!r}"
                    )
                if node.attr.startswith("_"):
                    raise ExpressionError(f"private attributes are not allowed in {source!r}")

    def evaluate(
        self,
        scope: Mapping[str, Any],
        prev: Mapping[str, Any] | None = None,
        functions: Mapping[str, Callable[..., Any]] | None = None,
    ) -> Any:
        try:
            return self._eval(self._body, scope, prev, functions or {})
        except ExpressionError:
            raise
        except ZeroDivisionError:
            raise ExpressionError(f"division by zero in {self.source!r}") from None
        except (TypeError, ValueError, OverflowError, IndexError, KeyError) as exc:
            raise ExpressionError(f"cannot evaluate {self.source!r}: {exc}") from None

    def _eval(
        self,
        node: ast.AST,
        scope: Mapping[str, Any],
        prev: Mapping[str, Any] | None,
        functions: Mapping[str, Callable[..., Any]],
    ) -> Any:
        if isinstance(node, ast.Constant):
            return node.value
        if isinstance(node, ast.Name):
            return self._lookup(node.id, scope, prev)
        if isinstance(node, ast.Attribute):
            if prev is None:
                raise ExpressionError(
                    f"'prev.{node.attr}' is not available on the first payload - "
                    f"give this field a 'start' value ({self.source!r})"
                )
            if node.attr not in prev:
                raise ExpressionError(
                    f"'prev.{node.attr}' is unknown in {self.source!r}; known: {_preview(prev)}"
                )
            return prev[node.attr]
        if isinstance(node, ast.BinOp):
            left = self._eval(node.left, scope, prev, functions)
            right = self._eval(node.right, scope, prev, functions)
            return self._binop(type(node.op), left, right)
        if isinstance(node, ast.UnaryOp):
            operand = self._eval(node.operand, scope, prev, functions)
            if not isinstance(node.op, ast.Not) and not _is_number(operand):
                raise ExpressionError(f"unary {type(node.op).__name__} needs a number in {self.source!r}")
            return _UNARY_OPS[type(node.op)](operand)
        if isinstance(node, ast.BoolOp):
            is_and = isinstance(node.op, ast.And)
            result: Any = is_and
            for value_node in node.values:
                result = self._eval(value_node, scope, prev, functions)
                if (not result) if is_and else result:
                    return result
            return result
        if isinstance(node, ast.Compare):
            left = self._eval(node.left, scope, prev, functions)
            for op, comparator in zip(node.ops, node.comparators, strict=True):
                right = self._eval(comparator, scope, prev, functions)
                if not _CMP_OPS[type(op)](left, right):
                    return False
                left = right
            return True
        if isinstance(node, ast.IfExp):
            branch = node.body if self._eval(node.test, scope, prev, functions) else node.orelse
            return self._eval(branch, scope, prev, functions)
        if isinstance(node, ast.Call):
            name = node.func.id  # type: ignore[attr-defined]  # validated in _validate
            func = PURE_FUNCTIONS.get(name) or functions.get(name)
            if func is None:
                raise ExpressionError(f"function '{name}' is not available in {self.source!r}")
            args = [self._eval(arg, scope, prev, functions) for arg in node.args]
            return func(*args)
        if isinstance(node, ast.Subscript):
            container = self._eval(node.value, scope, prev, functions)
            key = self._eval(node.slice, scope, prev, functions)
            if isinstance(container, Mapping):
                if key not in container:
                    raise ExpressionError(f"key {key!r} not found in {self.source!r}")
                return container[key]
            if isinstance(container, list | tuple | str) and isinstance(key, int):
                return container[key]
            raise ExpressionError(f"cannot index {type(container).__name__} with {key!r} in {self.source!r}")
        if isinstance(node, ast.Tuple | ast.List):
            return [self._eval(element, scope, prev, functions) for element in node.elts]
        raise ExpressionError(f"unsupported syntax in {self.source!r}")  # pragma: no cover

    def _lookup(self, ident: str, scope: Mapping[str, Any], prev: Mapping[str, Any] | None) -> Any:
        if ident == "prev":
            if prev is None:
                raise ExpressionError(f"'prev' is empty on the first payload ({self.source!r})")
            return prev
        if ident in scope:
            return scope[ident]
        if ident in CONSTANTS:
            return CONSTANTS[ident]
        raise ExpressionError(
            f"unknown name '{ident}' in {self.source!r}. Fields must be defined (with an 'as' alias) "
            f"before they are used; known names: {_preview(scope)}"
        )

    def _binop(self, op_type: type[ast.operator], left: Any, right: Any) -> Any:
        if isinstance(left, str) or isinstance(right, str):
            if op_type is ast.Add and isinstance(left, str) and isinstance(right, str):
                if len(left) + len(right) > MAX_STRING_LENGTH:
                    raise ExpressionError(f"string result too long in {self.source!r}")
                return left + right
            raise ExpressionError(f"only '+' between two strings is supported in {self.source!r}")
        if not _is_number(left) or not _is_number(right):
            raise ExpressionError(
                f"arithmetic needs numbers, got {type(left).__name__} and {type(right).__name__} "
                f"in {self.source!r}"
            )
        if op_type is ast.Pow and abs(right) > MAX_POWER_EXPONENT:
            raise ExpressionError(f"exponent larger than {MAX_POWER_EXPONENT} in {self.source!r}")
        return _BIN_OPS[op_type](left, right)

    def __repr__(self) -> str:
        return f"Expression({self.source!r})"


def _preview(mapping: Mapping[str, Any], limit: int = 25) -> str:
    keys = sorted(str(key) for key in mapping)
    shown = ", ".join(keys[:limit])
    return shown + (", ..." if len(keys) > limit else "") if keys else "(none)"
