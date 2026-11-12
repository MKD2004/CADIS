"""LLM client (Phase 3, task 3.1). No network: httpx.MockTransport plays the provider."""

import json

import httpx
import pytest
from fakes import FakeLLM

from cadis.answer import llm
from cadis.config import get_settings


def _ok(content='{"answer": "42"}', model="m"):
    return httpx.Response(200, json={
        "model": model,
        "choices": [{"message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 3},
    })


class Recorder:
    """MockTransport handler: answers per host, records requests."""

    def __init__(self, by_host):
        self.by_host = by_host
        self.requests = []

    def __call__(self, request):
        self.requests.append(request)
        reply = self.by_host[request.url.host]
        if isinstance(reply, Exception):
            raise reply
        return reply


def _configure(monkeypatch, fallback=True):
    monkeypatch.setenv("CADIS_LLM_PROVIDER", "gemini")
    monkeypatch.setenv("CADIS_LLM_MODEL", "gemini-test")
    monkeypatch.setenv("CADIS_LLM_API_KEY", "g-secret")
    if fallback:
        monkeypatch.setenv("CADIS_LLM_FALLBACK_PROVIDER", "groq")
        monkeypatch.setenv("CADIS_LLM_FALLBACK_MODEL", "groq-test")
        monkeypatch.setenv("CADIS_LLM_FALLBACK_API_KEY", "q-secret")
    get_settings.cache_clear()


def _client(monkeypatch, by_host, fallback=True):
    _configure(monkeypatch, fallback)
    rec = Recorder(by_host)
    return llm.build_llm_client(get_settings(), transport=httpx.MockTransport(rec)), rec


GEMINI = "generativelanguage.googleapis.com"
GROQ = "api.groq.com"
MSG = [{"role": "user", "content": "Reply in JSON."}]


def test_no_provider_means_extractive_mode():
    assert llm.build_llm_client(get_settings()) is None
    assert llm.get_llm_client() is None
    assert llm.llm_status() == {"enabled": False, "mode": "extractive"}


def test_gemini_request_shape(monkeypatch):
    client, rec = _client(monkeypatch, {GEMINI: _ok()}, fallback=False)
    resp = client.complete(MSG, json_mode=True)

    req = rec.requests[0]
    assert str(req.url) == "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
    assert req.headers["authorization"] == "Bearer g-secret"
    body = json.loads(req.content)
    assert body["model"] == "gemini-test"
    assert body["messages"] == MSG
    assert body["response_format"] == {"type": "json_object"}
    assert body["temperature"] == 0.0 and body["max_tokens"] == 2048
    assert resp.text == '{"answer": "42"}'
    assert resp.provider == "gemini" and resp.finish_reason == "stop"
    assert resp.usage["completion_tokens"] == 3
    assert resp.attempts == ("gemini:gemini-test",)


def test_json_mode_off_sends_no_response_format(monkeypatch):
    client, rec = _client(monkeypatch, {GEMINI: _ok("hi")}, fallback=False)
    client.complete(MSG, max_tokens=50, temperature=0.3)
    body = json.loads(rec.requests[0].content)
    assert "response_format" not in body
    assert body["max_tokens"] == 50 and body["temperature"] == 0.3


def test_groq_preset_url(monkeypatch):
    monkeypatch.setenv("CADIS_LLM_PROVIDER", "groq")
    monkeypatch.setenv("CADIS_LLM_MODEL", "gpt-oss-120b")
    monkeypatch.setenv("CADIS_LLM_API_KEY", "k")
    rec = Recorder({GROQ: _ok()})
    client = llm.build_llm_client(get_settings(), transport=httpx.MockTransport(rec))
    client.complete(MSG)
    assert str(rec.requests[0].url) == "https://api.groq.com/openai/v1/chat/completions"


def test_falls_back_to_groq_on_rate_limit(monkeypatch):
    limited = httpx.Response(429, headers={"retry-after": "12"},
                             json={"error": {"message": "quota exceeded"}})
    client, rec = _client(monkeypatch, {GEMINI: limited, GROQ: _ok(model="groq-test")})
    resp = client.complete(MSG, json_mode=True)
    assert resp.provider == "groq"
    assert resp.attempts == ("gemini:gemini-test", "groq:groq-test")
    assert [r.url.host for r in rec.requests] == [GEMINI, GROQ]
    assert rec.requests[1].headers["authorization"] == "Bearer q-secret"


@pytest.mark.parametrize("failure", [
    httpx.Response(503, text="overloaded"),
    httpx.ReadTimeout("slow"),
    httpx.ConnectError("no route"),
    httpx.Response(401, json={"error": {"message": "API key not valid"}}),
    httpx.Response(200, json={"unexpected": True}),
    httpx.Response(200, json={"choices": [{"message": {"content": ""}, "finish_reason": "length"}]}),
])
def test_any_primary_failure_uses_fallback(monkeypatch, failure):
    client, _ = _client(monkeypatch, {GEMINI: failure, GROQ: _ok()})
    assert client.complete(MSG).provider == "groq"


def test_primary_success_does_not_call_fallback(monkeypatch):
    client, rec = _client(monkeypatch, {GEMINI: _ok(), GROQ: _ok()})
    client.complete(MSG)
    assert [r.url.host for r in rec.requests] == [GEMINI]


def test_rate_limit_error_is_transient_and_keeps_retry_after(monkeypatch):
    limited = httpx.Response(429, headers={"retry-after": "7"}, json=[{"error": {"message": "slow down"}}])
    client, _ = _client(monkeypatch, {GEMINI: limited}, fallback=False)
    with pytest.raises(llm.LLMUnavailable) as e:
        client.complete(MSG)
    assert e.value.status == 429 and e.value.retry_after == 7.0
    assert "slow down" in str(e.value)


def test_bad_key_is_permanent_error(monkeypatch):
    client, _ = _client(monkeypatch, {GEMINI: httpx.Response(403, json={"error": {"message": "denied"}})},
                        fallback=False)
    with pytest.raises(llm.LLMError) as e:
        client.complete(MSG)
    assert not isinstance(e.value, llm.LLMUnavailable)
    assert e.value.status == 403


def test_all_providers_fail_raises_last_error(monkeypatch):
    client, _ = _client(monkeypatch, {GEMINI: httpx.Response(429, json={}),
                                      GROQ: httpx.Response(500, json={})})
    with pytest.raises(llm.LLMUnavailable) as e:
        client.complete(MSG)
    assert e.value.status == 500


@pytest.mark.parametrize("env, message", [
    ({"CADIS_LLM_PROVIDER": "gemini", "CADIS_LLM_API_KEY": "k"}, "CADIS_LLM_MODEL is required"),
    ({"CADIS_LLM_PROVIDER": "gemini", "CADIS_LLM_MODEL": "m"}, "CADIS_LLM_API_KEY is required"),
    ({"CADIS_LLM_PROVIDER": "mystery", "CADIS_LLM_MODEL": "m", "CADIS_LLM_API_KEY": "k"}, "not supported"),
    ({"CADIS_LLM_PROVIDER": "openai", "CADIS_LLM_MODEL": "m", "CADIS_LLM_API_KEY": "k"},
     "CADIS_LLM_BASE_URL is required"),
    ({"CADIS_LLM_FALLBACK_PROVIDER": "groq"}, "CADIS_LLM_PROVIDER is not"),
])
def test_incomplete_settings_are_rejected(monkeypatch, env, message):
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    with pytest.raises(llm.LLMConfigError, match=message):
        llm.build_llm_client(get_settings())
    status = llm.llm_status()
    assert status["enabled"] is False and message in status["error"]


def test_openai_compatible_with_custom_base_url(monkeypatch):
    for k, v in {"CADIS_LLM_PROVIDER": "OpenAI", "CADIS_LLM_MODEL": "m", "CADIS_LLM_API_KEY": "k",
                 "CADIS_LLM_BASE_URL": "https://llm.example.com/v1/"}.items():
        monkeypatch.setenv(k, v)
    rec = Recorder({"llm.example.com": _ok()})
    llm.build_llm_client(get_settings(), transport=httpx.MockTransport(rec)).complete(MSG)
    assert str(rec.requests[0].url) == "https://llm.example.com/v1/chat/completions"


def test_keys_never_appear_in_status_or_repr(monkeypatch):
    _configure(monkeypatch)
    status = llm.llm_status()
    assert status == {"enabled": True, "mode": "generative",
                      "providers": ["gemini:gemini-test", "groq:groq-test"]}
    text = json.dumps(status) + repr(get_settings()) + repr(llm.get_llm_client().clients)
    assert "g-secret" not in text and "q-secret" not in text


def test_health_reports_llm(monkeypatch):
    from fastapi.testclient import TestClient

    from cadis.main import app
    _configure(monkeypatch, fallback=False)
    with TestClient(app) as c:
        assert c.get("/health").json()["llm"]["providers"] == ["gemini:gemini-test"]


def test_fake_llm_replays_queue():
    fake = FakeLLM(['{"a": 1}', llm.LLMUnavailable("down")])
    assert fake.complete(MSG, json_mode=True).text == '{"a": 1}'
    with pytest.raises(llm.LLMUnavailable):
        fake.complete(MSG)
    assert fake.requests[0]["json_mode"] is True


def test_model_optional_only_for_listing(monkeypatch):
    """llm_check.py --models must work before a model is chosen; the app must not."""
    _configure(monkeypatch)
    monkeypatch.setenv("CADIS_LLM_MODEL", "")
    monkeypatch.setenv("CADIS_LLM_FALLBACK_MODEL", "")
    get_settings.cache_clear()
    with pytest.raises(llm.LLMConfigError, match="CADIS_LLM_MODEL"):
        llm.build_llm_client(get_settings())
    client = llm.build_llm_client(get_settings(), require_model=False)
    assert [c.model for c in client.clients] == ["", ""]


def test_dotenv_is_ignored_in_tests():
    from cadis.config import Settings
    assert Settings.model_config.get("env_file") is None
