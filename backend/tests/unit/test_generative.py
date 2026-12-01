"""Phase 3 tasks 3.2–3.3: structured claims from the LLM — reply validation,
the one retry, citation resolution, the source budget — and claim
verification (quote found, number rule, NLI entailment; ``FakeNLI`` from
conftest stands in for the model). /query in generative mode, with
fallbacks, is tested in test_retrieval.py; the real NLI model on trap
claims in tests/slow/test_trap_claims.py."""

import json

import pytest

from cadis.answer import generative, llm
from cadis.answer.generative import GenerationFailed, InvalidReply, build_sources, generate, parse_reply
from cadis.answer.verify import locate_quote, normalise
from cadis.retrieval.expand import Context
from cadis.retrieval.retrieve import RetrievedChunk
from fakes import FakeLLM

BASE = 1000                         # the context starts at this offset in the document
PART1 = "The company reported revenue of ₹50 crore in 2025.  Costs were “₹30 crore”."
PART2 = "It employs 120\npeople at two sites."
DOC = PART1 + "\n\n" + PART2


def _hit(cid, start, end, section="Finance", page=4):
    return RetrievedChunk(chunk_id=cid, document_id="doc1", document_title="Annual report",
                          section_id="s-" + section, section_path=section, page=page,
                          char_start=BASE + start, char_end=BASE + end, tokens=20,
                          text=DOC[start:end], score=1.0, rrf_score=0.1)


HITS = [_hit("c1", 0, len(PART1)), _hit("c2", len(PART1) + 2, len(DOC), section="Staff", page=5)]
CTX = Context("doc1", "Annual report", BASE, BASE + len(DOC), DOC, ["c1", "c2"], 4, 0)
OTHER = Context("doc2", "Board minutes", 0, 40, "The board met on 3 March 2025 in Pune.", [], None, 1)


def reply(*claims, status="answered"):
    return json.dumps({"status": status, "claims": [
        {"text": text, "citations": [{"source": s, "quote": q} for s, q in cites]} for text, cites in claims]})


def run(*replies, contexts=(CTX,), budget=10_000):
    fake = FakeLLM(replies)
    return generate("What was the revenue?", list(contexts), HITS, fake, budget_chars=budget), fake


# ── finding quotes ─────────────────────────────────────────────────────────────

def test_quote_found_despite_whitespace_quote_marks_and_case():
    assert locate_quote("employs 120 people", DOC) == (DOC.index("employs"), DOC.index(" at two"))
    start, end = locate_quote('costs were "₹30 crore"', DOC)
    assert DOC[start:end] == "Costs were “₹30 crore”"


def test_quote_not_found_or_empty():
    assert locate_quote("revenue of ₹60 crore", DOC) is None
    assert locate_quote("   ", DOC) is None


def test_normalise_keeps_an_index_into_the_original():
    text, index = normalise("a \n\t b—c")
    assert text == "a b-c" and index == [0, 1, 5, 6, 7]


# ── validating replies ─────────────────────────────────────────────────────────

LABELS = ["S1", "S2"]


@pytest.mark.parametrize("raw", [
    '```json\n{"status": "answered", "claims": [{"text": "x", "citations": [{"source": "S1", "quote": "q"}]}]}\n```',
    'Here you go: {"status": "answered", "claims": [{"text": "x", "citations": [{"source": 1, "quote": "q"}]}]}',
    '{"status": "answered", "claims": [{"text": "x", "citations": [{"source": "[s1]", "quote": "q"}]}], "note": 1}',
])
def test_reply_accepts_fences_chatter_and_label_variants(raw):
    assert parse_reply(raw, LABELS).claims[0].citations[0].source == "S1"


def test_not_in_documents_drops_any_claims():
    r = parse_reply(reply(("x", [("S1", "q")]), status="not_in_documents"), LABELS)
    assert r.status == "not_in_documents" and r.claims == []


@pytest.mark.parametrize("raw, problem", [
    ("not json at all", "not valid JSON"),
    ('{"status": "maybe", "claims": []}', "status"),
    ('{"status": "answered", "claims": []}', "at least one claim"),
    ('{"status": "answered", "claims": [{"text": "x", "citations": []}]}', "citations"),
    ('{"status": "answered", "claims": [{"text": "x", "citations": [{"source": "S1", "quote": ""}]}]}', "quote"),
    ('{"status": "answered", "claims": [{"text": "x", "citations": [{"source": "S9", "quote": "q"}]}]}', "unknown sources"),
])
def test_invalid_replies_explain_the_problem(raw, problem):
    with pytest.raises(InvalidReply, match=problem):
        parse_reply(raw, LABELS)


# ── generating ─────────────────────────────────────────────────────────────────

def test_claims_get_exact_quotes_offsets_chunks_and_numbers():
    out, fake = run(reply(
        ("Revenue was ₹50 crore in 2025.", [("S1", "revenue of ₹50 crore in 2025")]),
        ("Costs were ₹30 crore.", [("S1", 'Costs were "₹30 crore"')]),
        ("It employs 120 people", [("S1", "employs 120 people"), ("S1", "revenue of ₹50 crore in 2025")]),
    ))
    assert out["status"] == "answered"
    c1, c2, c3 = out["claims"]
    cite = c1["citations"][0]
    assert DOC[cite["char_start"] - BASE:cite["char_end"] - BASE] == cite["quote"] == "revenue of ₹50 crore in 2025"
    assert (cite["chunk_id"], cite["section_path"], cite["page"], cite["number"]) == ("c1", "Finance", 4, 1)
    assert c2["citations"][0]["quote"] == "Costs were “₹30 crore”"             # the document's wording
    staff = c3["citations"][0]
    assert (staff["chunk_id"], staff["section_path"], staff["page"]) == ("c2", "Staff", 5)
    assert [c["number"] for c in c3["citations"]] == [3, 1]                   # same quote, same number
    assert all(c["checks"]["passed"] and c["checks"]["supported"] == "entailed"
               and c["calculation"] is None for c in out["claims"])
    assert out["answer_text"] == ("Revenue was ₹50 crore in 2025 [1]. Costs were ₹30 crore [2]. "
                                  "It employs 120 people [3][1]")
    assert out["unsupported_claims"] == [] and out["timings"]["verify"] >= 0
    assert out["llm"]["sources"] == 1 and len(out["llm"]["calls"]) == 1


def test_request_is_json_mode_with_labelled_sources():
    _, fake = run(reply(("x", [("S2", "3 March 2025")])), contexts=(CTX, OTHER))
    req = fake.requests[0]
    assert req["json_mode"] is True
    system, user = req["messages"]
    assert "JSON" in system["content"] and "not_in_documents" in system["content"]
    assert "[S1] Annual report — Finance — page 4\nThe company" in user["content"]
    assert "[S2] Board minutes\nThe board met" in user["content"]
    assert user["content"].rstrip().endswith("Reply with the JSON object.")


def test_claim_with_an_invented_quote_is_not_shown():
    out, _ = run(reply(("Revenue grew 20%.", [("S1", "revenue grew by 20%")]),
                       ("Revenue was ₹50 crore.", [("S1", "revenue of ₹50 crore")])))
    assert out["status"] == "partially_supported"
    assert [c["text"] for c in out["claims"]] == ["Revenue was ₹50 crore."]
    assert out["answer_text"] == "Revenue was ₹50 crore [1]."
    bad = out["unsupported_claims"][0]
    assert bad["checks"]["reason"] == "quote_not_found" and bad["checks"]["dropped_quotes"] == ["revenue grew by 20%"]


def test_not_in_documents_from_the_llm():
    out, _ = run(reply(status="not_in_documents"))
    assert out["status"] == "not_in_documents" and out["claims"] == [] and out["answer_text"] == ""


def test_invalid_reply_is_retried_once_with_the_error():
    out, fake = run("Sorry, I cannot do JSON.", reply(("Revenue was ₹50 crore.", [("S1", "₹50 crore")])))
    assert out["status"] == "answered" and len(fake.requests) == 2
    retry = fake.requests[1]["messages"]
    assert retry[2] == {"role": "assistant", "content": "Sorry, I cannot do JSON."}
    assert "not valid JSON" in retry[3]["content"] and len(out["llm"]["calls"]) == 2


def test_second_invalid_reply_gives_up():
    with pytest.raises(GenerationFailed) as e:
        run("nope", '{"status": "answered", "claims": []}')
    assert e.value.reason == "invalid_reply" and "at least one claim" in e.value.detail


def test_llm_errors_give_up_without_retrying():
    fake = FakeLLM([llm.LLMUnavailable("both providers busy", provider="x", status=429), "unused"])
    with pytest.raises(GenerationFailed) as e:
        generate("q", [CTX], HITS, fake, budget_chars=10_000)
    assert e.value.reason == "llm_error" and len(fake.requests) == 1


# ── source budget ──────────────────────────────────────────────────────────────

def test_sources_stop_at_the_budget():
    assert [s.label for s in build_sources([CTX, OTHER], HITS, 10_000)] == ["S1", "S2"]
    assert [s.context for s in build_sources([CTX, OTHER], HITS, len(DOC) + 5)] == [CTX]
    first = build_sources([CTX, OTHER], HITS, 20)
    assert len(first) == 1 and first[0].text == DOC[:20]             # the best context is cut, not dropped


def test_quotes_are_only_found_in_the_text_the_llm_saw():
    with pytest.raises(GenerationFailed) as e:
        run(reply(("x", [("S1", "two sites")])), budget=len(PART1))
    assert e.value.reason == "no_supported_claims"
    assert e.value.unsupported_claims[0]["checks"]["reason"] == "quote_not_found"


def test_prompt_rules_are_present():
    for rule in ("Use only the sources", "One fact per claim", "word for word", "Never calculate"):
        assert rule in generative.SYSTEM_PROMPT


def test_generate_runs_the_checker_on_passed_claims_only(monkeypatch):
    from cadis.config import get_settings
    monkeypatch.setenv("CADIS_VERIFY_LLM", "true")
    get_settings.cache_clear()
    verdicts = json.dumps({"verdicts": [{"id": 1, "supported": False, "reason": "overreach"}]})
    out, fake = run(reply(("Revenue was ₹50 crore in 2025.", [("S1", "revenue of ₹50 crore in 2025")]),
                          ("Costs were ₹30 crore.", [("S1", 'Costs were "₹30 crore"')]),
                          ("Revenue grew 20%.", [("S1", "revenue grew by 20%")])), verdicts)
    assert len(fake.requests) == 2
    checked = fake.requests[1]["messages"][1]["content"]
    assert "[1] Claim: Revenue was ₹50 crore" in checked and "[2] Claim: Costs" in checked and "20%" not in checked
    assert out["status"] == "partially_supported" and [c["text"] for c in out["claims"]] == ["Costs were ₹30 crore."]
    assert sorted(c["checks"]["reason"] for c in out["unsupported_claims"]) == ["checker_rejected", "quote_not_found"]
    assert out["llm"]["checker"]["provider"] == "fake"


# ── calculations (task 3.4) ────────────────────────────────────────────────────

def calc_reply(text, expression, *inputs, unit="", citations=()):
    """inputs: (name, value, unit, source, quote)."""
    return json.dumps({"status": "answered", "claims": [{
        "text": text, "citations": [{"source": s, "quote": q} for s, q in citations],
        "calculation": {"expression": expression, "unit": unit, "inputs": [
            {"name": n, "value": v, "unit": u, "source": s, "quote": q} for n, v, u, s, q in inputs]}}]})


def test_calculation_claim_is_computed_cited_and_verified():
    out, _ = run(calc_reply("Revenue and costs total ₹{result}.", "a + b",
                            ("a", "50 crore", "INR", "S1", "revenue of ₹50 crore in 2025"),
                            ("b", "30 crore", "INR", "S1", "Costs were “₹30 crore”"), unit="INR"))
    assert out["status"] == "answered"
    (c,) = out["claims"]
    assert c["text"] == "Revenue and costs total ₹80 crore."
    assert c["calculation"]["result"] == "80 crore" and c["calculation"]["kind"] == "value"
    assert [i["citation"] for i in c["calculation"]["inputs"]] == [1, 2]
    assert [x["quote"] for x in c["citations"]] == ["revenue of ₹50 crore in 2025", "Costs were “₹30 crore”"]
    assert c["checks"]["passed"] and c["checks"]["supported"] == "calculated"
    assert out["answer_text"] == "Revenue and costs total ₹80 crore [1][2]."


def test_calculation_refused_by_the_calculator_is_not_shown():
    with pytest.raises(GenerationFailed) as e:
        run(calc_reply("Total {result}.", "a + b", ("a", "50 crore", "INR", "S1", "revenue of ₹50 crore"),
                       ("b", "120", "people", "S1", "employs 120 people")))
    bad = e.value.unsupported_claims[0]
    assert bad["checks"]["reason"] == "calculation_failed" and "different units" in bad["calculation"]["error"]
    assert bad["text"] == "Total {result}."                        # never filled with a made-up number


@pytest.mark.parametrize("claim, problem", [
    ({"text": "Total is 5.", "calculation": {"expression": "a + b", "inputs": [
        {"name": "a", "value": "2", "source": "S1", "quote": "q"}]}}, "{result}"),
    ({"text": "Total {result}.", "citations": [{"source": "S1", "quote": "q"}]}, "only for claims with a calculation"),
    ({"text": "Total {result}.", "calculation": {"expression": "__import__('os')", "inputs": [
        {"name": "a", "value": "2", "source": "S1", "quote": "q"}]}}, "allowed functions|not allowed"),
    ({"text": "Total {result}.", "calculation": {"expression": "a + a", "inputs": [
        {"name": "a", "value": "2", "source": "S1", "quote": "q"}, {"name": "a", "value": "3", "source": "S1", "quote": "q"}]}},
     "unique"),
    ({"text": "Total {result}.", "calculation": {"expression": "a", "inputs": [
        {"name": "a b", "value": "2", "source": "S1", "quote": "q"}]}}, "name"),
    ({"text": "Total {result}.", "calculation": {"expression": "a", "inputs": [
        {"name": "a", "value": "2", "source": "S7", "quote": "q"}]}}, "unknown sources"),
])
def test_invalid_calculations_are_sent_back(claim, problem):
    with pytest.raises(InvalidReply, match=problem):
        parse_reply(json.dumps({"status": "answered", "claims": [claim]}), LABELS)


def test_comparison_claim_needs_no_result_and_numeric_values_are_accepted():
    r = parse_reply(json.dumps({"status": "answered", "claims": [{
        "text": "Revenue was larger than costs.", "calculation": {"expression": "a > b", "inputs": [
            {"name": "a", "value": 50, "unit": "crore", "source": 1, "quote": "q"},
            {"name": "b", "value": "30", "unit": None, "source": "S1", "quote": "q"}]}}]}), LABELS)
    assert r.claims[0].calculation.inputs[0].value == "50" and r.claims[0].calculation.inputs[1].unit == ""


def test_false_comparison_is_not_shown():
    with pytest.raises(GenerationFailed) as e:
        run(calc_reply("Costs were larger than revenue.", "b > a",
                       ("a", "50 crore", "INR", "S1", "revenue of ₹50 crore"),
                       ("b", "30 crore", "INR", "S1", "Costs were “₹30 crore”")))
    assert e.value.unsupported_claims[0]["checks"]["reason"] == "comparison_false"


def test_prompt_explains_the_calculator():
    for rule in ("{result}", '"expression"', "percent_change(old, new)", "comparison"):
        assert rule in generative.SYSTEM_PROMPT
