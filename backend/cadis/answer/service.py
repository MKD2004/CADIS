"""Answer a question over a collection.

retrieve → expand (small-to-big) → then one of two modes:

* **extractive** (Phase 2): an exact span of a document, found by the QA
  model. Nothing is generated, so nothing can be invented.
* **generative** (Phase 3): the hosted LLM writes one-fact claims, each citing
  word-for-word quotes (``generative.py``), and every claim is verified
  (``verify.py``). If no LLM is configured, it fails, keeps replying with
  invalid JSON, or none of its claims pass the checks, the answer falls back
  to extractive mode and says why in ``fallback``.
* **auto** (default): generative when an LLM is configured, else extractive.

Both modes return the same shape (ARCHITECTURE_V2 §9): ``status``, ``mode``,
``answer_text`` and a list of ``claims`` with ``citations``.
"""

import logging
import time
from collections.abc import Sequence

from cadis.answer import generative, llm
from cadis.answer.extractive import answer_contexts
from cadis.config import get_settings
from cadis.models import registry
from cadis.retrieval.expand import Context, expand
from cadis.retrieval.retrieve import Retrieval, retrieve

log = logging.getLogger(__name__)

MODES = ("auto", "extractive", "generative")


def answer(question: str, allowed_collection_ids: Sequence[str],
           document_ids: Sequence[str] | None = None, mode: str = "auto") -> dict:
    if mode not in MODES:
        raise ValueError(f"mode must be one of {MODES}")
    if mode == "auto":
        mode = "generative" if llm.llm_status()["enabled"] else "extractive"
    t0 = time.perf_counter()
    result = retrieve(question, allowed_collection_ids, document_ids=document_ids)
    contexts = expand(result)
    t1 = time.perf_counter()
    timings = dict(result.timings_ms)
    timings["expand"] = round((t1 - t0) * 1000 - result.timings_ms.get("total", 0), 1)
    common = {"used_chunks": [h.chunk_id for h in result.hits], "timings_ms": timings,
              "sections": [t.phrase for t in result.targets]}

    fallback, unsupported = None, []
    if mode == "generative":
        try:
            client = llm.get_llm_client()
        except llm.LLMConfigError as e:
            client, fallback = None, {"reason": "llm_config_error", "detail": str(e)}
        if client is None:
            fallback = fallback or {"reason": "llm_not_configured", "detail": ""}
        elif not contexts:
            return {"status": "not_in_documents", "mode": "generative", "answer_text": "",
                    "claims": [], **common}
        else:
            try:
                out = generative.generate(question, contexts, result.hits, client,
                                          budget_chars=get_settings().llm_context_chars)
                timings.update(out.pop("timings"))
                timings["generate"] = round((time.perf_counter() - t1) * 1000, 1)
                return {**out, "mode": "generative", **common}
            except generative.GenerationFailed as e:
                log.warning("generative answer failed, using extractive mode: %s", e)
                fallback = {"reason": e.reason, "detail": e.detail}
                unsupported = e.unsupported_claims

    out = _extractive(question, result, contexts, timings)
    if fallback:
        out["fallback"] = fallback
        out["unsupported_claims"] = unsupported
    return {**out, **common}


def _extractive(question: str, result: Retrieval, contexts: list[Context], timings: dict) -> dict:
    t = time.perf_counter()
    tokenizer, model = registry.get_qa_pipe()
    span = answer_contexts(question, [c.text for c in contexts], tokenizer, model)
    timings["answer"] = round((time.perf_counter() - t) * 1000, 1)
    if not span["answer"]:
        return {"status": "not_in_documents", "mode": "extractive", "answer_text": "", "claims": []}

    ctx = contexts[span["context"]]
    start, end = ctx.char_start + span["start"], ctx.char_start + span["end"]
    cited = next((h for h in result.hits if h.document_id == ctx.document_id
                  and h.char_start <= start and end <= h.char_end), None)
    citation = {
        "document_id": ctx.document_id, "document_title": ctx.document_title,
        "chunk_id": cited.chunk_id if cited else (ctx.chunk_ids[0] if ctx.chunk_ids else None),
        "section_path": cited.section_path if cited else None,
        "page": cited.page if cited else ctx.page,
        "quote": span["answer"], "char_start": start, "char_end": end,
        "number": 1, "quote_found": True,
    }
    return {
        "status": "answered", "mode": "extractive", "answer_text": span["answer"],
        "claims": [{"text": span["answer"], "citations": [citation],
                    "checks": {"quote_found": True, "confidence": span["confidence"]},
                    "calculation": None}],
    }
