"""Check the configured LLM providers (Phase 3, ADR-019).

Sends one tiny JSON request to each provider in CADIS_LLM_* (primary and
fallback separately) and prints the reply, latency and token use. Use it after
setting keys, or when free-tier model names change.

    python backend/scripts/llm_check.py              # test each provider
    python backend/scripts/llm_check.py --models     # also list the models each key can use
"""

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cadis.answer import llm  # noqa: E402
from cadis.config import get_settings  # noqa: E402

PROMPT = [
    {"role": "system", "content": "Reply with a JSON object only."},
    {"role": "user", "content": 'Return JSON {"sum": <2 + 3>, "ok": true}.'},
]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--models", action="store_true", help="list model IDs available to each key")
    args = ap.parse_args()
    if hasattr(sys.stdout, "reconfigure"):          # Windows consoles default to cp1252
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    try:
        client = llm.build_llm_client(get_settings(), require_model=not args.models)
    except llm.LLMConfigError as e:
        print(f"Configuration error: {e}")
        return 2
    if client is None:
        print("No LLM configured (CADIS_LLM_PROVIDER is empty) → CADIS runs in extractive mode.")
        return 1

    clients = getattr(client, "clients", [client])
    failed = 0
    for c in clients:
        print(f"── {c.name}  ({c.base_url})")
        if args.models:
            try:
                models = c.list_models()
                print(f"   {len(models)} models: {', '.join(models[:40])}{' …' if len(models) > 40 else ''}")
            except llm.LLMError as e:
                print(f"   could not list models: {e}")
        if not c.model:
            print(f"   no model set yet: pick one above for CADIS_{'LLM' if c is clients[0] else 'LLM_FALLBACK'}_MODEL")
            continue
        t0 = time.perf_counter()
        try:
            r = c.complete(PROMPT, json_mode=True, max_tokens=256)
        except llm.LLMError as e:
            failed += 1
            kind = "temporary" if isinstance(e, llm.LLMUnavailable) else "permanent"
            print(f"   FAILED ({kind}): {e}")
            continue
        print(f"   ok in {(time.perf_counter() - t0) * 1000:.0f} ms · model {r.model} · "
              f"finish {r.finish_reason} · usage {r.usage}")
        print(f"   reply: {r.text.strip()[:200]}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
