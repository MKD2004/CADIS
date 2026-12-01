"""Phase 3 task 3.3: claim verification (ADR-017) — fuzzy quote matching,
sentence widening, the number rule and the NLI decision. ``FakeNLI``
(conftest) stands in for the model; the real one runs in tests/slow."""

import pytest

from cadis.answer import verify
from cadis.answer.verify import find_quote, numbers_in, sentence_span, verify_claims
from cadis.config import get_settings
from cadis.models import registry

SRC = ("The Authority commissioned its first battery at Harlow Ridge in May 2024. "
       "The system can store 1,100 megawatt-hours of energy and deliver 275 megawatts for four hours. "
       "The company reported revenue of ₹50 crore in 2025. Revenue did not fall.")
BASE = 500


# ── Check 1 ────────────────────────────────────────────────────────────────────

def test_exact_match_first():
    m = find_quote("the system can store 1,100", SRC)
    assert m.kind == "exact" and SRC[m.start:m.end] == "The system can store 1,100"


def test_fuzzy_match_allows_skipped_words_but_not_new_ones():
    m = find_quote("system can store 1100 megawatt-hours of energy and deliver megawatts", SRC)
    assert m.kind == "fuzzy" and m.skipped == 1                    # "275" left out
    assert SRC[m.start:m.end] == "system can store 1,100 megawatt-hours of energy and deliver 275 megawatts"
    assert find_quote("system can store 1,100 megawatt-hours of clean energy", SRC) is None   # "clean" is new
    assert find_quote("revenue of ₹60 crore", SRC) is None


def test_fuzzy_match_limits_skips():
    assert find_quote("The Authority Harlow Ridge", SRC) is None    # 5 words skipped > max(2, 4 // 8)


def test_sentence_span_with_the_sentence_before():
    i = SRC.index("1,100")
    s, e = sentence_span(SRC, i, i + 5)
    assert SRC[s:e].startswith("The system can store") and SRC[s:e].endswith("four hours.")
    s, e = sentence_span(SRC, i, i + 5, before=1)
    assert SRC[s:e].startswith("The Authority") and SRC[s:e].endswith("four hours.")
    s, e = sentence_span(SRC, 4, 13, before=3)                     # no sentence before the first
    assert s == 0


# ── the number rule ────────────────────────────────────────────────────────────

def test_numbers_are_compared_as_values():
    assert set(numbers_in("1,100 MWh, 2.50%, VX-7890 and 17th")) == set(numbers_in("1100 2.5 17"))   # VX-7890 is a name
    assert set(numbers_in("for four hours", words=True)) == set(numbers_in("4"))
    assert numbers_in("for four hours") == {}                      # words only on the quote side


def test_calculation_values_are_allowed():
    calc = {"expression": "a + b", "inputs": [{"name": "a", "value": "125"}, {"value": 275}], "result": "400"}
    assert verify.calculation_numbers(calc) == set(numbers_in("125 275 400"))
    assert verify.calculation_numbers(None) == set()


# ── verify_claims ──────────────────────────────────────────────────────────────

def claim(text, *quotes, calculation=None):
    cites = []
    for q in quotes:
        m = find_quote(q, SRC)
        cites.append({"source": "S1", "quote": SRC[m.start:m.end] if m else q,
                      "char_start": BASE + m.start if m else None, "char_end": BASE + m.end if m else None,
                      "quote_found": bool(m), "quote_match": m.kind if m else None})
    return {"text": text, "citations": cites, "calculation": calculation}


def check(*claims):
    claims = list(claims)
    verify_claims(claims, {"S1": (SRC, BASE)})
    return [c["checks"] for c in claims], claims


def test_supported_claim_passes():
    (c,), _ = check(claim("Revenue was ₹50 crore in 2025.", "revenue of ₹50 crore in 2025"))
    assert c["passed"] and c["supported"] == "entailed" and c["premise"] == "quote" and c["support_score"] > 0.9


def test_trap_number_fails_before_nli(monkeypatch):
    nli = registry.get_nli()
    monkeypatch.setattr(registry, "get_nli", lambda: nli)
    (c,), _ = check(claim("Revenue increased by 20% in 2025.", "revenue of ₹50 crore in 2025"))
    assert not c["passed"] and c["reason"] == "number_not_in_quotes" and c["unsupported_numbers"] == ["20"]
    assert nli.calls == []                                         # the model never ran


def test_contradiction_fails():
    (c,), _ = check(claim("Revenue did not rise in 2025.", "revenue of ₹50 crore in 2025"))
    assert not c["passed"] and c["reason"] == "not_entailed" and c["supported"] == "contradicted"


def test_claim_needing_the_sentence_before_is_widened():
    (c,), (cl,) = check(claim("The Harlow Ridge battery can store 1,100 megawatt-hours.",
                              "can store 1,100 megawatt-hours"))
    assert c["passed"] and c["premise"] == "sentences"
    cite = cl["citations"][0]
    assert cite["quote"].startswith("The Authority commissioned") and cite["quote"].endswith("four hours.")
    assert SRC[cite["char_start"] - BASE:cite["char_end"] - BASE] == cite["quote"]


def test_quotes_are_checked_together_and_unfound_ones_dropped():
    (c,), (cl,) = check(claim("Harlow Ridge reported revenue of ₹50 crore.",
                              "battery at Harlow Ridge", "revenue of ₹50 crore", "profit of ₹9 crore"))
    assert c["passed"] and c["dropped_quotes"] == ["profit of ₹9 crore"] and len(cl["citations"]) == 2


def test_no_quote_found_fails():
    (c,), _ = check(claim("Profit was ₹9 crore.", "profit of ₹9 crore"))
    assert not c["passed"] and c["reason"] == "quote_not_found" and c["quote_found"] is False


def calc_claim(text, expression, *inputs, unit=None, extra_quotes=()):
    """A claim whose number comes from the calculator; ``inputs``: (name, value, unit, quote)."""
    from cadis.answer.calculator import CalculationError, calculate
    ins = [{"name": n, "value": v, "unit": u} for n, v, u, _ in inputs]
    try:
        calc = calculate(expression, ins, unit)
    except CalculationError as e:
        calc = {"kind": "error", "expression": expression, "error": str(e), "inputs": ins}
    c = claim(text.replace("{result}", str(calc.get("result"))), *[q for *_, q in inputs], *extra_quotes,
              calculation=calc)
    return c


def test_calculated_claim_passes_without_nli(monkeypatch):
    nli = registry.get_nli()
    monkeypatch.setattr(registry, "get_nli", lambda: nli)
    (c,), (cl,) = check(calc_claim("Two such batteries would store {result} megawatt-hours.", "a * 2",
                                   ("a", "1,100", "megawatt-hours", "can store 1,100 megawatt-hours")))
    assert cl["text"] == "Two such batteries would store 2,200 megawatt-hours."
    assert c["passed"] and c["supported"] == "calculated" and c["premise"] == "calculation" and c["numbers_ok"]
    assert nli.calls == []                                         # NLI cannot check arithmetic
    assert cl["citations"][0]["context"].startswith("The Authority")   # for the evidence checker


def test_calculation_with_scales_and_number_words():
    (c,), _ = check(calc_claim("Storage plus power is {result}.", "a + b",
                               ("a", "1,100", "MW", "store 1,100 megawatt-hours"),
                               ("b", "four", "MW", "for four hours")))
    assert c["passed"]


@pytest.mark.parametrize("value, reason", [
    ("1,200", "input_not_in_quote"),          # not the figure in the quote
    ("1,100 million", "input_not_in_quote"),  # scale word not in the quote
    ("lots", "calculation_failed"),
])
def test_calculation_inputs_must_come_from_their_quotes(value, reason):
    (c,), _ = check(calc_claim("Two batteries store {result} MWh.", "a * 2",
                               ("a", value, "MWh", "can store 1,100 megawatt-hours")))
    assert not c["passed"] and c["reason"] == reason


def test_calculation_unit_mismatch_fails():
    (c,), _ = check(calc_claim("Total {result}.", "a + b", ("a", "1,100", "MWh", "store 1,100 megawatt-hours"),
                               ("b", "275", "MW", "deliver 275 megawatts")))
    assert not c["passed"] and c["reason"] == "calculation_failed" and "different units" in c["calculation_error"]


def test_comparison_must_be_true():
    good = calc_claim("The battery stores more MWh than it delivers MW.", "a > b",
                      ("a", "1,100", "", "store 1,100 megawatt-hours"), ("b", "275", "", "deliver 275 megawatts"))
    bad = calc_claim("The battery delivers more than it stores.", "b > a",
                     ("a", "1,100", "", "store 1,100 megawatt-hours"), ("b", "275", "", "deliver 275 megawatts"))
    (g, b), _ = check(good, bad)
    assert g["passed"] and not b["passed"] and b["reason"] == "comparison_false"


def test_calculated_claim_cannot_slip_in_other_numbers():
    (c,), _ = check(calc_claim("In 2030 two batteries will store {result} MWh.", "a * 2",
                               ("a", "1,100", "MWh", "can store 1,100 megawatt-hours")))
    assert not c["passed"] and c["unsupported_numbers"] == ["2030"]


def test_calculation_input_quote_must_be_found():
    (c,), _ = check(calc_claim("Two batteries store {result} MWh.", "a * 2", ("a", "1,100", "MWh", "stores 1,100 GWh")))
    assert not c["passed"] and c["reason"] == "quote_not_found"


def test_checker_sees_the_calculation():
    import json
    from fakes import FakeLLM
    _, claims = check(calc_claim("Two batteries store {result} MWh.", "a * 2",
                                 ("a", "1,100", "MWh", "can store 1,100 megawatt-hours")))
    fake = FakeLLM([json.dumps({"verdicts": [{"id": 1, "supported": True, "reason": "ok"}]})])
    verify.check_with_llm(claims, fake)
    assert "Calculation: a * 2 = 2,200 MWh (a = 1,100 MWh)" in fake.requests[0]["messages"][1]["content"]
    assert "calculator" in fake.requests[0]["messages"][0]["content"]


def test_nli_can_be_switched_off(monkeypatch):
    monkeypatch.setenv("CADIS_VERIFY_NLI", "false")
    get_settings.cache_clear()
    (ok, trap), _ = check(claim("Revenue did not rise in 2025.", "revenue of ₹50 crore in 2025"),
                          claim("Revenue grew 20%.", "revenue of ₹50 crore in 2025"))
    assert ok["passed"] and ok["supported"] == "not_checked" and ok["support_score"] is None
    assert not trap["passed"] and trap["reason"] == "number_not_in_quotes"


def test_threshold_is_a_setting(monkeypatch):
    monkeypatch.setenv("CADIS_NLI_THRESHOLD", "0.99")
    get_settings.cache_clear()
    (c,), _ = check(claim("Revenue was ₹50 crore in 2025.", "revenue of ₹50 crore in 2025"))
    assert not c["passed"] and c["supported"] == "entailed"        # 0.94 < 0.99


def test_entailment_reads_the_label_order_from_the_model():
    [(label, p)] = verify.entailment([("Revenue did not fall.", "Revenue did not fall.")])
    assert label == "entailed" and p == pytest.approx(0.94)
    assert verify.entailment([]) == []


# ── LLM evidence checker ───────────────────────────────────────────────────────

def passed_claims():
    _, claims = check(claim("Revenue was ₹50 crore in 2025.", "revenue of ₹50 crore in 2025"),
                      claim("The company reported ₹50 crore.", "reported revenue of ₹50 crore"))
    assert all(c["checks"]["passed"] for c in claims)
    return claims


def test_checker_can_only_reject():
    import json
    from fakes import FakeLLM
    claims = passed_claims()
    fake = FakeLLM([json.dumps({"verdicts": [{"id": 1, "supported": True, "reason": "stated"},
                                             {"id": 2, "supported": False, "reason": "says revenue, not profit"}]})])
    info = verify.check_with_llm(claims, fake)
    assert claims[0]["checks"]["passed"] and claims[0]["checks"]["checker"]["supported"] is True
    assert not claims[1]["checks"]["passed"] and claims[1]["checks"]["reason"] == "checker_rejected"
    assert claims[1]["checks"]["checker"]["reason"] == "says revenue, not profit"
    assert info["provider"] == "fake"
    req = fake.requests[0]
    assert req["json_mode"] and "JSON" in req["messages"][0]["content"]
    user = req["messages"][1]["content"]
    assert '[1] Claim: Revenue was ₹50 crore in 2025.\nEvidence: "revenue of ₹50 crore in 2025"' in user
    assert "Context: " in user and "[2] Claim: The company reported ₹50 crore." in user


@pytest.mark.parametrize("reply", [
    "not json", '{"verdicts": "nope"}', '{"other": []}',
    __import__("cadis.answer.llm", fromlist=["x"]).LLMUnavailable("busy", provider="fake", status=429),
])
def test_checker_fails_open(reply):
    from fakes import FakeLLM
    claims = passed_claims()
    fake = FakeLLM([reply, reply])
    info = verify.check_with_llm(claims, fake)
    assert "error" in info and all(c["checks"]["passed"] and c["checks"]["checker"] is None for c in claims)
    assert len(fake.requests) == (1 if isinstance(reply, Exception) else 2)   # one retry for bad replies


def test_checker_retries_an_unreadable_reply():
    import json
    from fakes import FakeLLM
    claims = passed_claims()
    fake = FakeLLM(['{"verdicts": [{"id": 1, "supported": tru', json.dumps({"verdicts": [
        {"id": 1, "supported": False, "reason": "x"}, {"id": 2, "supported": True, "reason": "y"}]})])
    verify.check_with_llm(claims, fake)
    assert [c["checks"]["passed"] for c in claims] == [False, True]
    assert "not valid JSON" in fake.requests[1]["messages"][-1]["content"]


def test_checker_ignores_missing_or_odd_verdicts():
    import json
    from fakes import FakeLLM
    claims = passed_claims()
    verify.check_with_llm(claims, FakeLLM([json.dumps({"verdicts": [{"id": 2, "supported": "no"}]})]))
    assert all(c["checks"]["passed"] and c["checks"]["checker"] is None for c in claims)


def test_checker_is_not_called_without_claims():
    from fakes import FakeLLM
    fake = FakeLLM([])
    assert verify.check_with_llm([], fake) == {} and fake.requests == []


def test_numbers_inside_identifiers_are_not_numbers():
    assert set(numbers_in("VX-7890 arm: 14.2 months; KC-400 at $42; RX-210")) == set(numbers_in("14.2 42"))
    assert set(numbers_in("iOS 19 in September 2025, a 5-year plan")) == set(numbers_in("19 2025 5"))


def test_calculated_claim_may_name_things_from_the_context():
    (c,), _ = check(calc_claim("Harlow Ridge (opened May 2024) would store {result} MWh twice over.", "a * 2",
                               ("a", "1,100", "MWh", "can store 1,100 megawatt-hours")))
    assert c["passed"]                                            # 2024 is in the sentence before the quote
