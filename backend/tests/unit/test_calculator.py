"""Phase 3 task 3.4: the deterministic calculator (ADR-018)."""

from decimal import Decimal

import pytest

from cadis.answer.calculator import (CalculationError, Quantity, calculate, evaluate, format_number,
                                     format_result, is_comparison, normalise_unit, parse_value, word_number)


def inp(name, value, unit=None):
    return {"name": name, "value": value, "unit": unit}


# ── the eval set's numeric questions ───────────────────────────────────────────

@pytest.mark.parametrize("expression, inputs, unit, result", [
    ("a + b", [inp("a", "120", "pens"), inp("b", "80", "pens")], "pens", "200"),                         # n01
    ("a + b", [inp("a", "2.5 billion", "USD"), inp("b", "400 million", "$")], "USD", "2.9 billion"),     # t11
    ("b - a", [inp("a", "2019", "year"), inp("b", "2025", "years")], "years", "6"),                       # t10
    ("b - a", [inp("a", "45", "percent"), inp("b", "55", "%")], "percentage points", "10"),              # c08
    ("a - b", [inp("a", "14.2", "months"), inp("b", "5.8", "months")], "months", "8.4"),                  # m08
    ("a * b", [inp("a", "125,000", "USD per month"), inp("b", "twenty-four", "months")], "USD", "3,000,000"),  # l08
    ("a * b", [inp("a", "42", "USD"), inp("b", "15,000", "modules")], "USD", "630,000"),                 # n02
    ("sum(a, b, c)", [inp("a", "310", "people"), inp("b", "145", "people"), inp("c", "62", "people")], "people", "517"),
    ("b - a", [inp("a", "3.2", "gigawatts"), inp("b", "4.7", "gigawatts")], "gigawatts", "1.5"),        # n04
])
def test_eval_numeric_questions(expression, inputs, unit, result):
    out = calculate(expression, inputs, unit)
    assert out["kind"] == "value" and out["result"] == result


def test_crore_and_lakh_are_converted():
    out = calculate("a + b", [inp("a", "₹50 crore", "INR"), inp("b", "₹5 lakh", "rupees")], "INR")
    assert out["result"] == "50.05 crore" and Decimal(out["result_value"]) == Decimal("500500000")


def test_money_is_exact():
    out = calculate("a + b + c", [inp("a", "0.1", "USD"), inp("b", "0.2", "USD"), inp("c", "0.3", "USD")], "USD")
    assert out["result"] == "0.6" and out["result_value"] == "0.6"            # not 0.6000000000000001


def test_functions():
    q = {"a": Quantity(Decimal(10), "usd"), "b": Quantity(Decimal(15), "usd"), "c": Quantity(Decimal(20), "usd")}
    assert evaluate("average(a, b, c)", q).value == 15
    assert evaluate("max(a, b, c) - min(a, b, c)", q).value == 10
    pc = evaluate("percent_change(a, b)", q)
    assert pc.value == 50 and pc.unit == "percent"
    assert evaluate("(a + b) / 5", q).value == 5


def test_comparison_is_an_assertion():
    inputs = [inp("a", "73", "percent"), inp("b", "61", "percent")]
    assert calculate("a > b", inputs) == {"kind": "comparison", "expression": "a > b", "result": True,
                                           "inputs": [{"name": "a", "value": "73", "unit": "percent"},
                                                      {"name": "b", "value": "61", "unit": "percent"}]}
    assert calculate("a < b", inputs)["result"] is False
    assert is_comparison("a >= b") and not is_comparison("a - b")


# ── refusals ───────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("expression, error", [
    ("__import__('os').system('x')", "not allowed|only numbers|allowed functions"),
    ("a ** 2", "not allowed"),
    ("open('f')", "allowed functions"),
    ("a.real", "not allowed"),
    ("[a, b]", "not allowed"),
    ("a if b else c", "not allowed"),
    ("lambda: 1", "not allowed"),
    ("a +", "not a valid expression"),
    ("'5' + a", "only numbers"),
    ("a > b > c", "one operator"),
    ("(a > b) + 1", "whole expression"),
    ("sum()", "allowed functions"),
    ("sum(a, start=b)", "allowed functions"),
    ("x + 1", "unknown name"),
    ("a / 0", "division by zero"),
    ("a" + " + a" * 100, "characters|too long"),
])
def test_unsafe_or_invalid_expressions_are_refused(expression, error):
    with pytest.raises(CalculationError, match=error):
        calculate(expression, [inp("a", "1"), inp("b", "2")])


@pytest.mark.parametrize("expression, units", [
    ("a + b", ("pens", "boxes")), ("a - b", ("USD", "INR")), ("a > b", ("months", "years")),
    ("average(a, b)", ("pens", "boxes")), ("percent_change(a, b)", ("USD", "pens")),
])
def test_different_units_are_not_combined(expression, units):
    with pytest.raises(CalculationError, match="different units"):
        calculate(expression, [inp("a", "5", units[0]), inp("b", "3", units[1])])


def test_declared_unit_must_match_a_simple_result():
    with pytest.raises(CalculationError, match="the result is in pen, not box"):
        calculate("a + b", [inp("a", "5", "pens"), inp("b", "3", "pens")], "boxes")
    assert calculate("a * b", [inp("a", "42", "USD"), inp("b", "10", "modules")], "USD")["unit"] == "USD"


def test_inputs_must_be_numbers_and_unique():
    with pytest.raises(CalculationError, match="not a number"):
        calculate("a + 1", [inp("a", "many")])
    with pytest.raises(CalculationError, match="twice"):
        calculate("a + a", [inp("a", "1"), inp("a", "2")])


# ── parsing and formatting ─────────────────────────────────────────────────────

@pytest.mark.parametrize("text, number, scaled, scale", [
    ("2.5 billion", "2.5", "2500000000", "billion"), ("$1,240", "1240", "1240", None),
    ("₹50 crore", "50", "500000000", "crore"), ("400 million", "400", "400000000", "million"),
    ("2.5bn", "2.5", "2500000000", "bn"), ("15%", "15", "15", None), ("1,100 megawatt-hours", "1100", "1100", None),
    ("twenty-four", "24", "24", None), ("seven", "7", "7", None), (125000, "125000", "125000", None),
    ("5 m", "5", "5", None),
])
def test_parse_value(text, number, scaled, scale):
    assert parse_value(text) == (Decimal(number), Decimal(scaled), scale)


def test_word_numbers():
    assert word_number("Thirty six") == 36 and word_number("twelve") == 12 and word_number("hundred") is None


@pytest.mark.parametrize("unit, norm", [
    ("USD", "usd"), ("$", "usd"), ("dollars", "usd"), ("₹", "inr"), ("Rupees", "inr"), ("%", "percent"),
    ("percentage points", "percent"), ("Pens", "pen"), ("modules", "module"), ("gigawatts", "gigawatt"),
    ("months", "month"), ("glass", "glass"), ("", None), (None, None),
])
def test_normalise_unit(unit, norm):
    assert normalise_unit(unit) == norm


def test_formatting():
    assert format_number(Decimal("3000000.000")) == "3,000,000"
    assert format_number(Decimal(2) / Decimal(3)) == "0.6667"
    assert format_result(Decimal("2900000000"), ["billion", "million"]) == "2.9 billion"
    assert format_result(Decimal("900000000"), ["billion", "million"]) == "900 million"
    assert format_result(Decimal("517"), []) == "517"
