"""Trap claims (Phase 3, ADR-017): real quotes from the eval documents under
true claims and under deliberately wrong ones (wrong numbers, misused quotes,
contradictions, wrong entities, overreach, swapped roles). Runs the real NLI
model (CADIS_NLI_MODEL; ~740 MB on first run). Skipped by default:

    pytest backend -m slow -k trap -s      # -s prints the table
"""

import json
from pathlib import Path

import pytest

from cadis.answer.verify import find_quote, verify_claims

pytestmark = pytest.mark.slow

EVAL = Path(__file__).resolve().parents[3] / "data" / "eval"
ITEMS = [json.loads(line) for line in (EVAL / "trap_claims.jsonl").read_text(encoding="utf-8").splitlines() if line]


def run_items(items):
    """Each item as a one-citation claim over its whole document, verified (quote,
    numbers, NLI) as in production; returns the claims."""
    docs = {d: (EVAL / "documents" / f"{d}.txt").read_text(encoding="utf-8") for d in {i["doc"] for i in items}}
    claims = []
    for it in items:
        m = find_quote(it["quote"], docs[it["doc"]])
        claims.append({"text": it["claim"], "calculation": None, "citations": [{
            "source": it["doc"], "quote": docs[it["doc"]][m.start:m.end], "char_start": m.start,
            "char_end": m.end, "quote_found": True, "quote_match": m.kind}]})
    verify_claims(claims, {d: (t, 0) for d, t in docs.items()})
    return claims


# NLI alone cannot catch overreach ("granted Breakthrough designation" →
# "approved", "would peak" → "cut") or number comparisons (99.95 vs a 99.9
# target); the LLM evidence checker catches those (second test).
NLI_BLIND = {"trap06", "trap11", "trap12"}


def test_trap_claims_are_caught_and_true_claims_pass():
    results = [c["checks"] for c in run_items(ITEMS)]
    print(f"\n{'id':8} {'kind':16} {'expect':6} {'got':6} {'reason':22} {'label':12} score  premise")
    wrong = []
    for it, c in zip(ITEMS, results):
        got = "pass" if c["passed"] else "fail"
        if got != it["expect"]:
            wrong.append(it["id"])
        score = "" if c["support_score"] is None else f"{c['support_score']:.2f}"
        print(f"{it['id']:8} {it['kind']:16} {it['expect']:6} {got:6} {str(c.get('reason') or ''):22} "
              f"{c['supported']:12} {score:6} {c.get('premise', '')}")
    traps = [i for i in ITEMS if i["expect"] == "fail"]
    true = [i for i in ITEMS if i["expect"] == "pass"]
    missed = [i["id"] for i in traps if i["id"] in wrong]
    rejected = [i["id"] for i in true if i["id"] in wrong]
    print(f"quote + number + NLI: traps caught {len(traps) - len(missed)}/{len(traps)}; "
          f"true claims passed {len(true) - len(rejected)}/{len(true)}")
    assert not set(missed) - NLI_BLIND, f"traps not caught: {sorted(set(missed) - NLI_BLIND)}"
    assert len(rejected) <= len(true) // 5, f"too many true claims rejected: {rejected}"


def test_llm_checker_on_what_nli_lets_through(monkeypatch):
    """Needs CADIS_LLM_* in the repo's .env (real API calls; skipped otherwise)."""
    from cadis.answer import llm
    from cadis.answer.verify import check_with_llm
    from cadis.config import Settings, get_settings
    monkeypatch.setitem(Settings.model_config, "env_file", str(EVAL.parents[1] / ".env"))
    get_settings.cache_clear()
    llm.get_llm_client.cache_clear()
    client = llm.get_llm_client()
    if client is None:
        pytest.skip("no LLM configured in .env")
    survivors = [(it, c) for it, c in zip(ITEMS, run_items(ITEMS)) if c["checks"]["passed"]]
    claims = [c for _, c in survivors]
    info = check_with_llm(claims, client)
    assert "error" not in info, info
    print(f"\nchecker {info['provider']}:{info['model']} in {info['latency_ms']} ms")
    wrong = []
    for (it, _), cl in zip(survivors, claims):
        got = "pass" if cl["checks"]["passed"] else "fail"
        wrong += [it["id"]] if got != it["expect"] else []
        print(f"{it['id']:8} {it['expect']:6} {got:6} {ascii(cl['checks']['checker'])}")
    traps = [i for i in ITEMS if i["expect"] == "fail"]
    print(f"all checks: traps caught {sum(1 for i in traps if i['id'] not in wrong)}/{len(traps)}")
    assert not wrong, f"checker got these wrong: {wrong}"
