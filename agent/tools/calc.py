"""calculator: a safe arithmetic evaluator over Python's AST (no eval/exec)."""
from __future__ import annotations

import ast
import math
import operator
from typing import Any

MAX_LEN = 1000
MAX_POW = 10_000
MAX_INT_DIGITS = 5000

_BIN = {
    ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod, ast.Pow: operator.pow,
}
_UN = {ast.UAdd: operator.pos, ast.USub: operator.neg}
_FUNCS: dict[str, Any] = {
    name: getattr(math, name)
    for name in (
        "sqrt", "exp", "log", "log2", "log10", "sin", "cos", "tan", "asin", "acos", "atan", "atan2",
        "sinh", "cosh", "tanh", "floor", "ceil", "fabs", "factorial", "gcd", "hypot", "degrees", "radians",
        "comb", "perm", "isqrt",
    )
}
_FUNCS.update({"abs": abs, "round": round, "min": min, "max": max, "sum": lambda *a: sum(a)})
_CONSTS = {"pi": math.pi, "e": math.e, "tau": math.tau, "inf": math.inf}


class CalcError(ValueError):
    pass


def _check(v: Any) -> Any:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise CalcError("only numbers are supported")
    if isinstance(v, int) and abs(v) > 10 ** MAX_INT_DIGITS:
        raise CalcError("number too large")
    return v


def _eval(node: ast.AST) -> Any:
    if isinstance(node, ast.Expression):
        return _eval(node.body)
    if isinstance(node, ast.Constant):
        return _check(node.value)
    if isinstance(node, ast.BinOp) and type(node.op) in _BIN:
        a, b = _eval(node.left), _eval(node.right)
        if isinstance(node.op, ast.Pow) and abs(b) > MAX_POW:
            raise CalcError("exponent too large")
        if isinstance(node.op, ast.Mult) and isinstance(a, int) and isinstance(b, int) and \
                (len(str(abs(a))) + len(str(abs(b)))) > MAX_INT_DIGITS:
            raise CalcError("number too large")
        return _check(_BIN[type(node.op)](a, b))
    if isinstance(node, ast.UnaryOp) and type(node.op) in _UN:
        return _check(_UN[type(node.op)](_eval(node.operand)))
    if isinstance(node, ast.Name) and node.id in _CONSTS:
        return _CONSTS[node.id]
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _FUNCS and not node.keywords:
        args = [_eval(a) for a in node.args]
        if node.func.id == "factorial" and args and args[0] > 1000:
            raise CalcError("factorial argument too large")
        return _check(_FUNCS[node.func.id](*args))
    raise CalcError(f"unsupported expression: {type(node).__name__}")


def calculate(expression: str) -> Any:
    expr = str(expression or "").strip().replace("^", "**")
    if not expr:
        raise CalcError("empty expression")
    if len(expr) > MAX_LEN:
        raise CalcError("expression too long")
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError as exc:
        raise CalcError("syntax error") from exc
    try:
        return _eval(tree)
    except ZeroDivisionError as exc:
        raise CalcError("division by zero") from exc
    except OverflowError as exc:
        raise CalcError("overflow") from exc
    except (TypeError, ValueError) as exc:
        if isinstance(exc, CalcError):
            raise
        raise CalcError(str(exc)) from exc
