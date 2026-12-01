import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(__file__))   # make `fakes` importable

from cadis.answer import extractive, llm  # noqa: E402
from cadis.config import Settings, get_settings  # noqa: E402

_ENV_PREFIXES = ("CADIS_",)
_LEGACY_ENV = ("QA_MODEL", "SUM_MODEL", "NER_MODEL", "EMB_MODEL", "FRONTEND_URL")

EVAL_DOCS = Path(__file__).resolve().parents[2] / "data" / "eval" / "documents"


@pytest.fixture(autouse=True)
def clean_state(monkeypatch, tmp_path, request):
    """Each test starts with default settings, an empty passage cache and its
    own data directory (so nothing is ever written to ./var)."""
    for key in list(os.environ):
        if key.startswith(_ENV_PREFIXES) or key in _LEGACY_ENV:
            monkeypatch.delenv(key, raising=False)
    # Never read a developer's .env (it may hold real LLM keys).
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    monkeypatch.setenv("CADIS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CADIS_RUN_WORKER", "false")
    monkeypatch.setenv("CADIS_VERIFY_LLM", "false")    # tests that want the checker turn it on
    monkeypatch.setenv("CADIS_LLM_RETRY_WAIT_SECONDS", "0")   # never sleep on a mocked 429
    get_settings.cache_clear()
    llm.get_llm_client.cache_clear()
    extractive.passage_cache.clear()
    if request.node.get_closest_marker("slow") is None:    # claim checks never load the real NLI model
        from fakes import FakeNLI
        from cadis.models import registry
        monkeypatch.setattr(registry, "get_nli", FakeNLI)
    yield
    get_settings.cache_clear()
    getattr(llm.get_llm_client, "cache_clear", lambda: None)()   # a test may have swapped it
    extractive.passage_cache.clear()


@pytest.fixture
def v2(monkeypatch):
    """V2 storage in the test's temp dir: migrated SQLite, a fake embedder and
    an in-memory vector store. Use ``v2_chroma`` for the real ChromaDB."""
    from fakes import FakeEmbedder, FakeReranker, InMemoryVectorStore

    from cadis.index import vector_store
    from cadis.models import registry
    from cadis.storage import db, repositories

    emb, reranker = FakeEmbedder(), FakeReranker()
    monkeypatch.setattr(registry, "get_embedder", lambda: emb)
    monkeypatch.setattr(registry, "get_reranker", lambda: reranker)
    store = InMemoryVectorStore()
    vector_store.set_vector_store(store)
    db.init_db()
    with db.session_scope() as s:
        repositories.ensure_tenant(s, get_settings().default_tenant)
    yield store
    vector_store.set_vector_store(None)
    db.dispose_engines()


@pytest.fixture
def v2_chroma(monkeypatch):
    """Like ``v2`` but with a real on-disk ChromaDB (integration tests)."""
    from fakes import FakeEmbedder, FakeReranker

    from cadis.index import vector_store
    from cadis.models import registry
    from cadis.storage import db, repositories

    emb, reranker = FakeEmbedder(), FakeReranker()
    monkeypatch.setattr(registry, "get_embedder", lambda: emb)
    monkeypatch.setattr(registry, "get_reranker", lambda: reranker)
    vector_store.set_vector_store(None)
    db.init_db()
    with db.session_scope() as s:
        repositories.ensure_tenant(s, get_settings().default_tenant)
    yield vector_store.get_vector_store()
    vector_store.set_vector_store(None)
    db.dispose_engines()
