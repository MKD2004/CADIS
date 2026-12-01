"""The deterministic calculator (Phase 3, task 3.4, ADR-018).

The LLM never does arithmetic. For a claim that needs a calculation it gives
named inputs — each a value copied from a quote, with its unit — and an
expression over the names (``"a + b"``). This module evaluates it:

* the expression is parsed with ``ast`` and only numbers, input names,
  ``+ - * /``, brackets, ``sum average min max percent_change`` and one
  comparison (``a > b``) are allowed — never ``eval()``;
* values are ``Decimal``, so money is exact; scale words are applied first
  ("2.5 billion" + "400 million" = 2.9 billion; "₹50 crore" + "₹5 lakh");
* units are checked: adding, subtracting, averaging or comparing different
  units ("pens" and "boxes") is refused. Multiplying or dividing combines
  them (price per unit × units); the result then takes the unit the LLM
  declared.

A comparison (``a > b``) is an assertion: the claim states the conclusion
("VX-7890 had the higher response rate") and is shown only if it is true.
"""

import ast
import re
from dataclasses import dataclass
from decimal import Decimal, DivisionByZero, InvalidOperation, localcontext

MAX_EXPRESSION = 200
MAX_NODES = 60

SCALES = {
    "thousand": Decimal(10) ** 3, "k": Decimal(10) ** 3,
    "million": Decimal(10) ** 6, "mn": Decimal(10) ** 6,          # no bare "m"/"b": metres, bytes
    "billion": Decimal(10) ** 9, "bn": Decimal(10) ** 9,
    "trillion": Decimal(10) ** 12, "tn": Decimal(10) ** 12,
    "lakh": Decimal(10) ** 5, "lakhs": Decimal(10) ** 5, "lac": Decimal(10) ** 5,
    "crore": Decimal(10) ** 7, "crores": Decimal(10) ** 7, "cr": Decimal(10) ** 7,
}
_DISPLAY_SCALES = ["trillion", "billion", "million", "crore", "lakh", "thousand"]

_UNIT_ALIASES = {
    "$": "usd", "us$": "usd", "usd": "usd", "dollar": "usd", "us dollar": "usd",
    "₹": "inr", "inr": "inr", "rs": "inr", "rupee": "inr", "indian rupee": "inr",
    "€": "eur", "eur": "eur", "euro": "eur", "£": "gbp", "gbp": "gbp", "pound": "gbp",
    "%": "percent", "percent": "percent", "per cent": "percent", "percentage point": "percent",
    "percentage": "percent", "pp": "percent",
    "yr": "year", "mo": "month", "hr": "hour", "min": "minute",
}

_ONES = ("zero one two three four five six seven eight nine ten eleven twelve thirteen "
         "fourteen fifteen sixteen seventeen eighteen nineteen").split()
_TENS = "twenty thirty forty fifty sixty seventy eighty ninety".split()
WORD_NUMBERS = {w: i for i, w in enumerate(_ONES)} | {w: 10 * i for i, w in enumerate(_TENS, 2)}
_WORD_NUMBER = re.compile(
    r"\b(" + "|".join(_TENS) + r")(?:[\s-](" + "|".join(_ONES[1:10]) + r"))?\b|\b(" + "|".join(_ONES) + r")\b",
    re.I)


class CalculationError(ValueError):
    """The expression is not allowed, cannot be evaluated, or mixes units."""


@dataclass(frozen=True)
class Quantity:
    value: Decimal
    unit: str | None = None          # normalised; None = a plain number


# ── values and units ───────────────────────────────────────────────────────────

def word_number(text: str) -> int | None:
    """'twenty-four' → 24, 'seven' → 7; None if ``text`` is not a number word."""
    m = _WORD_NUMBER.fullmatch(text.strip().lower())
    if not m:
        return None
    if m.group(3):
        return WORD_NUMBERS[m.group(3)]
    return WORD_NUMBERS[m.group(1)] + (WORD_NUMBERS[m.group(2)] if m.group(2) else 0)


def word_numbers(text: str):
    """(value, as written) for number words in running text: "for twenty-four months" → (24, "twenty-four")."""
    for m in _WORD_NUMBER.finditer(text):
        yield word_number(m.group(0)), m.group(0)


_VALUE = re.compile(r"^\s*([^\d\s]{0,3}?)\s*(-?\d[\d,]*(?:\.\d+)?)\s*([a-z]*)\b\.?\s*(.*)$", re.I)


def parse_value(text) -> tuple[Decimal, Decimal, str | None]:
    """A value as written in a quote → (number as written, scaled value, scale word).

    "2.5 billion" → (2.5, 2500000000, "billion"); "$1,240" → (1240, 1240, None);
    "twenty-four" → (24, 24, None); "15%" → (15, 15, None).
    """
    s = str(text).strip()
    if (w := word_number(s)) is not None:
        return Decimal(w), Decimal(w), None
    m = _VALUE.match(s)
    if not m:
        raise CalculationError(f"not a number: {s!r}")
    try:
        number = Decimal(m.group(2).replace(",", ""))
    except InvalidOperation:
        raise CalculationError(f"not a number: {s!r}") from None
    scale = m.group(3).lower() or None
    if scale and scale not in SCALES:
        scale = None                                     # "15 pens", "73 percent": no scale
    return number, number * SCALES[scale] if scale else number, scale


def normalise_unit(unit: str | None) -> str | None:
    """'USD' / '$' / 'dollars' → 'usd'; 'Pens' → 'pen'; 'per cent' → 'percent'."""
    if unit is None:
        return None
    u = re.sub(r"\s+", " ", str(unit).strip().lower())
    if not u:
        return None
    if u in _UNIT_ALIASES:
        return _UNIT_ALIASES[u]
    words = u.split(" ")
    if len(words[-1]) > 3 and words[-1].endswith("s") and not words[-1].endswith("ss"):
        words[-1] = words[-1][:-1]                         # plural → singular
    u = " ".join(words)
    return _UNIT_ALIASES.get(u, u)


# ── evaluation ─────────────────────────────────────────────────────────────────

def _same_unit(op: str, *qs: Quantity) -> str | None:
    units = {q.unit for q in qs if q.unit is not None}
    if len(units) > 1:
        raise CalculationError(f"cannot {op} different units: {' and '.join(sorted(units))}")
    return units.pop() if units else None


def _combine(a: str | None, b: str | None, sep: str) -> str | None:
    if a is None or b is None:
        return a or (None if sep == "*" else (f"1/{b}" if b else None))
    return f"{a}{sep}{b}"


def _sum(*qs):
    return Quantity(sum((q.value for q in qs), Decimal(0)), _same_unit("add", *qs))


def _average(*qs):
    return Quantity(_sum(*qs).value / len(qs), _same_unit("average", *qs))


def _min(*qs):
    return Quantity(min(q.value for q in qs), _same_unit("compare", *qs))


def _max(*qs):
    return Quantity(max(q.value for q in qs), _same_unit("compare", *qs))


def _percent_change(old, new):
    _same_unit("compare", old, new)
    if old.value == 0:
        raise CalculationError("percent change from zero")
    return Quantity((new.value - old.value) / old.value * 100, "percent")


FUNCTIONS = {"sum": _sum, "average": _average, "avg": _average, "mean": _average,
             "min": _min, "max": _max, "percent_change": _percent_change}
_COMPARE = {ast.Gt: lambda a, b: a > b, ast.GtE: lambda a, b: a >= b, ast.Lt: lambda a, b: a < b,
            ast.LtE: lambda a, b: a <= b, ast.Eq: lambda a, b: a == b, ast.NotEq: lambda a, b: a != b}


def parse_expression(expression: str) -> ast.Expression:
    """Parse and check that only allowed syntax is used (no evaluation)."""
    if not expression or len(expression) > MAX_EXPRESSION:
        raise CalculationError(f"expression must be 1–{MAX_EXPRESSION} characters")
    try:
        tree = ast.parse(expression.strip(), mode="eval")
    except SyntaxError:
        raise CalculationError(f"not a valid expression: {expression!r}") from None
    nodes = list(ast.walk(tree))
    if len(nodes) > MAX_NODES:
        raise CalculationError("expression is too long")
    allowed = (ast.Expression, ast.BinOp, ast.UnaryOp, ast.Constant, ast.Name, ast.Load, ast.Call,
               ast.Compare, ast.Add, ast.Sub, ast.Mult, ast.Div, ast.USub, ast.UAdd, *_COMPARE)
    for node in nodes:
        if not isinstance(node, allowed):
            raise CalculationError(f"not allowed in an expression: {type(node).__name__}")
        if isinstance(node, ast.Constant) and (isinstance(node.value, bool)
                                               or not isinstance(node.value, (int, float))):
            raise CalculationError(f"only numbers are allowed, not {node.value!r}")
        if isinstance(node, ast.Call) and (not isinstance(node.func, ast.Name) or node.func.id not in FUNCTIONS
                                           or node.keywords or not node.args):
            raise CalculationError(f"allowed functions: {', '.join(sorted(FUNCTIONS))}")
        if isinstance(node, ast.Compare) and (node is not tree.body or len(node.ops) != 1):
            raise CalculationError("a comparison must be the whole expression, with one operator")
    return tree


def is_comparison(expression: str) -> bool:
    return isinstance(parse_expression(expression).body, ast.Compare)


def evaluate(expression: str, values: dict[str, Quantity]) -> Quantity | bool:
    """Evaluate ``expression`` over named quantities (a comparison gives a bool)."""
    tree = parse_expression(expression)

    def ev(node) -> Quantity:
        if isinstance(node, ast.Constant):
            return Quantity(Decimal(str(node.value)))
        if isinstance(node, ast.Name):
            if node.id in FUNCTIONS or node.id not in values:
                raise CalculationError(f"unknown name {node.id!r}; inputs are {sorted(values)}")
            return values[node.id]
        if isinstance(node, ast.UnaryOp):
            q = ev(node.operand)
            return Quantity(-q.value if isinstance(node.op, ast.USub) else q.value, q.unit)
        if isinstance(node, ast.BinOp):
            a, b = ev(node.left), ev(node.right)
            if isinstance(node.op, ast.Add):
                return Quantity(a.value + b.value, _same_unit("add", a, b))
            if isinstance(node.op, ast.Sub):
                return Quantity(a.value - b.value, _same_unit("subtract", a, b))
            if isinstance(node.op, ast.Mult):
                return Quantity(a.value * b.value, _combine(a.unit, b.unit, "*"))
            if b.value == 0:
                raise CalculationError("division by zero")
            unit = None if a.unit == b.unit else _combine(a.unit, b.unit, "/")
            return Quantity(a.value / b.value, unit)
        if isinstance(node, ast.Call):
            return FUNCTIONS[node.func.id](*[ev(a) for a in node.args])
        raise CalculationError(f"not allowed: {type(node).__name__}")   # pragma: no cover

    with localcontext() as ctx:
        ctx.prec = 34
        ctx.traps[DivisionByZero] = True
        body = tree.body
        if isinstance(body, ast.Compare):
            a, b = ev(body.left), ev(body.comparators[0])
            _same_unit("compare", a, b)
            return _COMPARE[type(body.ops[0])](a.value, b.value)
        return ev(body)


# ── formatting ─────────────────────────────────────────────────────────────────

def format_number(value: Decimal, places: int = 4) -> str:
    """Up to ``places`` decimals, trailing zeros dropped, thousands separated."""
    q = value.quantize(Decimal(1).scaleb(-places)).normalize()
    if q == q.to_integral():
        q = q.quantize(Decimal(1))
    return format(q, ",f")


def format_result(value: Decimal, scales: list[str]) -> str:
    """In the largest scale the inputs used that fits: 2.9e9 with
    ["billion", "million"] → "2.9 billion"; otherwise plain."""
    used = [s for s in _DISPLAY_SCALES if s in {_canonical_scale(x) for x in scales}]
    for s in used:
        if abs(value) >= SCALES[s]:
            return f"{format_number(value / SCALES[s])} {s}"
    return format_number(value)


def _canonical_scale(s: str) -> str:
    return {"k": "thousand", "mn": "million", "bn": "billion",
            "tn": "trillion", "lakhs": "lakh", "lac": "lakh", "crores": "crore", "cr": "crore"}.get(s, s)


# ── the whole step ─────────────────────────────────────────────────────────────

def calculate(expression: str, inputs: list[dict], unit: str | None = None) -> dict:
    """Run a calculation request. ``inputs``: dicts with ``name``, ``value``
    (as written in the quote) and ``unit``. Returns the ``calculation`` field
    of a claim; raises ``CalculationError``."""
    values, scales, shown = {}, [], []
    for inp in inputs:
        name = str(inp["name"])
        if name in values:
            raise CalculationError(f"input {name!r} is given twice")
        _, scaled, scale = parse_value(inp["value"])
        values[name] = Quantity(scaled, normalise_unit(inp.get("unit")))
        scales += [scale] if scale else []
        shown.append({"name": name, "value": str(inp["value"]), "unit": inp.get("unit") or None})
    result = evaluate(expression, values)
    if isinstance(result, bool):
        return {"kind": "comparison", "expression": expression, "inputs": shown, "result": result}
    declared = normalise_unit(unit)
    if result.unit and declared and "*" not in result.unit and "/" not in result.unit and result.unit != declared:
        raise CalculationError(f"the result is in {result.unit}, not {declared}")
    return {"kind": "value", "expression": expression, "inputs": shown,
            "result": format_result(result.value, scales), "result_value": str(result.value),
            "unit": unit or next((i.get("unit") for i in inputs if i.get("unit")
                                  and normalise_unit(i["unit"]) == result.unit), result.unit)}
