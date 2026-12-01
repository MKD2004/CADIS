"""The LLM behind generated answers (Phase 3, task 3.1; DECISIONS ADR-019).

Every LLM call in CADIS goes through an ``LLMClient``. The rest of the code
never knows which provider answered, so switching providers is a settings
change.

Providers are free hosted tiers reached through their **OpenAI-compatible**
chat endpoints, so one implementation covers them all:

- ``gemini`` — Google AI Studio (primary)
- ``groq``   — Groq (fallback when Gemini is rate-limited or down)
- ``openai`` — any other OpenAI-compatible endpoint (set ``CADIS_LLM_BASE_URL``)

A hosted model was chosen over a local one so the LLM does not compete for RAM
and CPU with MiniLM, the cross-encoder and (later) the NLI model.

No provider configured → ``get_llm_client()`` returns ``None`` and CADIS
answers in extractive mode, as before.

Errors:
- ``LLMUnavailable`` — temporary (429 rate limit, 5xx, timeout, network). The
  next provider is tried.
- ``LLMError`` — anything else (bad key, bad request, unreadable reply). Also
  falls through to the next provider, but is logged as an error because it
  usually means a configuration mistake.
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Protocol

import httpx

from cadis.config import Settings, get_settings

log = logging.getLogger(__name__)

# OpenAI-compatible base URLs of the supported free tiers.
PROVIDER_BASE_URLS = {
    "gemini": "https://generativelanguage.googleapis.com/v1beta/openai",
    "groq": "https://api.groq.com/openai/v1",
}
OPENAI_COMPATIBLE = "openai"

_TRANSIENT_STATUS = {408, 409, 425, 429, 500, 502, 503, 504}


class LLMError(Exception):
    """The provider could not produce an answer (permanent for this request)."""

    def __init__(self, message: str, *, provider: str = "", status: int | None = None):
        super().__init__(f"{provider}: {message}" if provider else message)
        self.provider = provider
        self.status = status


class LLMUnavailable(LLMError):
    """Temporary failure: rate limit, server error, timeout or network."""

    def __init__(self, message: str, *, provider: str = "", status: int | None = None,
                 retry_after: float | None = None):
        super().__init__(message, provider=provider, status=status)
        self.retry_after = retry_after


class LLMConfigError(ValueError):
    """CADIS_LLM_* settings are incomplete or contradictory."""


@dataclass(frozen=True)
class LLMResponse:
    text: str
    provider: str
    model: str
    finish_reason: str | None = None          # "stop", "length", …
    usage: dict = field(default_factory=dict)  # prompt/completion token counts if reported
    latency_ms: float = 0.0
    attempts: tuple[str, ...] = ()             # providers tried, in order (incl. the one that answered)


class LLMClient(Protocol):
    name: str

    def complete(self, messages: list[dict], *, json_mode: bool = False,
                 max_tokens: int | None = None,
                 temperature: float | None = None) -> LLMResponse:
        """Chat completion. ``messages`` use the OpenAI shape
        (``[{"role": "system"|"user"|"assistant", "content": str}]``).

        ``json_mode`` asks the provider for a JSON object. Groq requires the
        word "JSON" to appear in the messages when it is on; the caller still
        validates the JSON (task 3.2).
        """
        ...


class OpenAICompatibleClient:
    """POST {base_url}/chat/completions with a bearer key."""

    def __init__(self, *, provider: str, model: str, api_key: str, base_url: str,
                 timeout: float = 30.0, max_tokens: int = 2048, temperature: float = 0.0,
                 transport: httpx.BaseTransport | None = None):
        self.provider = provider
        self.model = model
        self.name = f"{provider}:{model}"
        self.base_url = base_url.rstrip("/")
        self.max_tokens = max_tokens
        self.temperature = temperature
        self._http = httpx.Client(
            timeout=timeout, transport=transport,
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        )

    def __repr__(self) -> str:            # never print the key
        return f"OpenAICompatibleClient({self.name!r}, base_url={self.base_url!r})"

    def complete(self, messages, *, json_mode=False, max_tokens=None, temperature=None):
        body = {
            "model": self.model,
            "messages": messages,
            "max_tokens": max_tokens or self.max_tokens,
            "temperature": self.temperature if temperature is None else temperature,
        }
        if json_mode:
            body["response_format"] = {"type": "json_object"}

        t0 = time.perf_counter()
        try:
            r = self._http.post(f"{self.base_url}/chat/completions", json=body)
        except httpx.TimeoutException as e:
            raise LLMUnavailable(f"timed out ({e.__class__.__name__})", provider=self.name) from e
        except httpx.HTTPError as e:
            raise LLMUnavailable(f"network error: {e}", provider=self.name) from e
        latency = (time.perf_counter() - t0) * 1000

        if r.status_code != 200:
            detail = _error_detail(r)
            if r.status_code in _TRANSIENT_STATUS:
                raise LLMUnavailable(f"HTTP {r.status_code}: {detail}", provider=self.name,
                                     status=r.status_code, retry_after=_retry_after(r))
            raise LLMError(f"HTTP {r.status_code}: {detail}", provider=self.name, status=r.status_code)

        try:
            data = r.json()
            choice = data["choices"][0]
            text = choice["message"].get("content") or ""
        except (ValueError, KeyError, IndexError, TypeError, AttributeError) as e:
            raise LLMError(f"unexpected response shape: {r.text[:200]!r}", provider=self.name) from e
        if not text.strip():
            raise LLMError(f"empty reply (finish_reason={choice.get('finish_reason')})",
                           provider=self.name)
        return LLMResponse(
            text=text, provider=self.provider, model=data.get("model") or self.model,
            finish_reason=choice.get("finish_reason"), usage=data.get("usage") or {},
            latency_ms=round(latency, 1), attempts=(self.name,),
        )

    def list_models(self) -> list[str]:
        """Model IDs the key can use (GET {base_url}/models). For setup checks."""
        r = self._http.get(f"{self.base_url}/models")
        if r.status_code != 200:
            raise LLMError(f"HTTP {r.status_code}: {_error_detail(r)}", provider=self.name,
                           status=r.status_code)
        return sorted(m.get("id", "") for m in r.json().get("data", []))

    def close(self) -> None:
        self._http.close()


class FallbackClient:
    """Tries each client in order until one answers.

    When every client failed and at least one was rate-limited with a short
    wait (``retry_after`` ≤ ``max_wait`` seconds — free tiers say "try again in
    3.6s"), it waits once for the shortest such wait and retries that client.
    """

    def __init__(self, clients: list[LLMClient], max_wait: float = 0.0, sleep=time.sleep):
        if not clients:
            raise ValueError("FallbackClient needs at least one client")
        self.clients = clients
        self.max_wait = max_wait
        self._sleep = sleep
        self.name = " → ".join(c.name for c in clients)

    def complete(self, messages, *, json_mode=False, max_tokens=None, temperature=None):
        kwargs = {"json_mode": json_mode, "max_tokens": max_tokens, "temperature": temperature}
        tried: list[str] = []
        errors: list[tuple[LLMClient, LLMError]] = []
        for client in self.clients:
            tried.append(client.name)
            try:
                resp = client.complete(messages, **kwargs)
            except LLMUnavailable as e:
                log.warning("LLM %s unavailable: %s", client.name, e)
                errors.append((client, e))
            except LLMError as e:
                log.error("LLM %s failed: %s", client.name, e)
                errors.append((client, e))
            else:
                return LLMResponse(**{**resp.__dict__, "attempts": tuple(tried)})
        waits = [(e.retry_after, i) for i, (_, e) in enumerate(errors)
                 if isinstance(e, LLMUnavailable) and e.retry_after is not None and e.retry_after <= self.max_wait]
        if waits:
            wait, i = min(waits)
            client = errors[i][0]
            log.info("all LLM providers busy; waiting %.1f s for %s", wait, client.name)
            self._sleep(wait + 0.25)
            tried.append(client.name)
            resp = client.complete(messages, **kwargs)              # a second failure is raised
            return LLMResponse(**{**resp.__dict__, "attempts": tuple(tried)})
        raise errors[-1][1]


def build_llm_client(settings: Settings,
                     transport: httpx.BaseTransport | None = None,
                     *, require_model: bool = True) -> LLMClient | None:
    """Client from CADIS_LLM_* settings; ``None`` when no provider is set.

    ``require_model=False`` lets ``llm_check.py --models`` list a key's models
    before a model is chosen; such clients can list models but not complete.
    """
    clients = []
    for role, provider, model, key, base_url in (
        ("LLM", settings.llm_provider, settings.llm_model,
         settings.llm_api_key, settings.llm_base_url),
        ("LLM_FALLBACK", settings.llm_fallback_provider, settings.llm_fallback_model,
         settings.llm_fallback_api_key, settings.llm_fallback_base_url),
    ):
        provider = provider.strip().lower()
        if not provider:
            if role == "LLM" and settings.llm_fallback_provider.strip():
                raise LLMConfigError("CADIS_LLM_FALLBACK_PROVIDER is set but CADIS_LLM_PROVIDER is not")
            continue
        if provider not in PROVIDER_BASE_URLS and provider != OPENAI_COMPATIBLE:
            raise LLMConfigError(
                f"CADIS_{role}_PROVIDER={provider!r} is not supported; "
                f"use one of {sorted([*PROVIDER_BASE_URLS, OPENAI_COMPATIBLE])}")
        url = base_url.strip() or PROVIDER_BASE_URLS.get(provider, "")
        if not url:
            raise LLMConfigError(f"CADIS_{role}_BASE_URL is required for provider 'openai'")
        if require_model and not model.strip():
            raise LLMConfigError(f"CADIS_{role}_MODEL is required when CADIS_{role}_PROVIDER is set")
        if not key.get_secret_value().strip():
            raise LLMConfigError(f"CADIS_{role}_API_KEY is required when CADIS_{role}_PROVIDER is set")
        clients.append(OpenAICompatibleClient(
            provider=provider, model=model.strip(), api_key=key.get_secret_value().strip(),
            base_url=url, timeout=settings.llm_timeout_seconds,
            max_tokens=settings.llm_max_tokens, temperature=settings.llm_temperature,
            transport=transport,
        ))
    if not clients:
        return None
    wait = settings.llm_retry_wait_seconds
    if len(clients) == 1 and wait <= 0:
        return clients[0]
    return FallbackClient(clients, max_wait=wait)


@lru_cache(maxsize=1)
def get_llm_client() -> LLMClient | None:
    """The configured client, built once per process. ``None`` → extractive mode.

    Look it up through the module (``llm.get_llm_client()``) so tests can
    replace it with ``monkeypatch.setattr(llm, "get_llm_client", ...)``.
    """
    return build_llm_client(get_settings())


def llm_status() -> dict:
    """Safe summary for /health (no keys)."""
    try:
        client = get_llm_client()
    except LLMConfigError as e:
        return {"enabled": False, "mode": "extractive", "error": str(e)}
    if client is None:
        return {"enabled": False, "mode": "extractive"}
    return {"enabled": True, "mode": "generative", "providers": client.name.split(" → ")}


_WAIT_IN_BODY = re.compile(r'(?:try again in|retryDelay"?\s*:\s*"?)\s*([\d.]+)\s*(ms|s)\b', re.I)


def _retry_after(r: httpx.Response) -> float | None:
    """Seconds to wait: the ``retry-after`` header, else the error text
    (Groq: "Please try again in 3.6s"; Gemini: ``"retryDelay": "15s"``)."""
    try:
        return float(r.headers["retry-after"])
    except (KeyError, ValueError):
        pass
    m = _WAIT_IN_BODY.search(r.text or "")
    if not m:
        return None
    return float(m.group(1)) / (1000 if m.group(2).lower() == "ms" else 1)


def _error_detail(r: httpx.Response) -> str:
    try:
        err = r.json()
        if isinstance(err, list) and err:      # Gemini sometimes wraps errors in a list
            err = err[0]
        msg = err.get("error", err)
        if isinstance(msg, dict):
            msg = msg.get("message", msg)
        return str(msg)[:300]
    except (ValueError, AttributeError):
        return r.text[:300]
