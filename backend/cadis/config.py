"""All CADIS settings in one place (DECISIONS ADR-021).

Every setting is read from an environment variable with the ``CADIS_`` prefix
(or a ``.env`` file in development). The V1 names ``QA_MODEL``, ``SUM_MODEL``,
``NER_MODEL``, ``EMB_MODEL`` and ``FRONTEND_URL`` are still accepted as
fallbacks so existing deployments keep working during the migration.

No other module should call ``os.getenv`` — import ``get_settings()`` instead.
"""

from functools import lru_cache
from pathlib import Path

from pydantic import AliasChoices, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


def _env(name: str, *legacy: str) -> AliasChoices:
    """Accept CADIS_<NAME> first, then any V1 variable names."""
    return AliasChoices(f"CADIS_{name}", *legacy)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # ── Service ────────────────────────────────────────────────────────────────
    service_name: str = "CADIS API"
    service_version: str = "2.1"

    # Comma-separated extra CORS origins. FRONTEND_URL (V1) is a single origin.
    frontend_urls: str = Field("", validation_alias=_env("FRONTEND_URLS", "FRONTEND_URL"))

    # ── Model IDs ──────────────────────────────────────────────────────────────
    spacy_model: str = Field("en_core_web_sm", validation_alias=_env("SPACY_MODEL"))
    emb_model: str = Field("all-MiniLM-L6-v2", validation_alias=_env("EMB_MODEL", "EMB_MODEL"))
    ner_model: str = Field("dslim/bert-base-NER", validation_alias=_env("NER_MODEL", "NER_MODEL"))
    qa_model: str = Field("deepset/roberta-base-squad2", validation_alias=_env("QA_MODEL", "QA_MODEL"))
    sum_model: str = Field("sshleifer/distilbart-cnn-12-6", validation_alias=_env("SUM_MODEL", "SUM_MODEL"))

    # ── Extractive QA ──────────────────────────────────────────────────────────
    qa_window: int = Field(384, validation_alias=_env("QA_WINDOW"))            # tokens per sliding window
    qa_stride: int = Field(128, validation_alias=_env("QA_STRIDE"))            # overlap between windows
    qa_max_answer_tokens: int = Field(40, validation_alias=_env("QA_MAX_ANSWER_TOKENS"))
    qa_top_k: int = Field(20, validation_alias=_env("QA_TOP_K"))               # start/end candidates per window
    qa_max_passages: int = Field(6, validation_alias=_env("QA_MAX_PASSAGES"))  # passages retrieved per question
    # Retrieval passages are sized in the *embedding model's* tokens and are
    # always capped below what that model can read (MiniLM: 256 incl. specials).
    # V1 used 200 words, which is ~244–260 tokens and could be cut off.
    passage_tokens: int = Field(220, validation_alias=_env("PASSAGE_TOKENS"))
    passage_overlap_tokens: int = Field(50, validation_alias=_env("PASSAGE_OVERLAP_TOKENS"))
    passage_cache_size: int = Field(8, validation_alias=_env("PASSAGE_CACHE_SIZE"))  # documents kept

    # ── NER ────────────────────────────────────────────────────────────────────
    ner_chunk_tokens: int = Field(400, validation_alias=_env("NER_CHUNK_TOKENS"))  # BERT limit is 512
    # "first" groups at word level. V1 used "simple", which can split one word
    # into several entities ("Ai" + "##sha Patel" for "Aisha Patel").
    ner_aggregation: str = Field("first", validation_alias=_env("NER_AGGREGATION"))

    # ── Embeddings view (keeps /api/process responses small) ───────────────────
    sim_matrix_max: int = Field(20, validation_alias=_env("SIM_MATRIX_MAX"))       # rows/cols sent
    vector_preview_max: int = Field(50, validation_alias=_env("VECTOR_PREVIEW_MAX"))
    top_pairs: int = Field(5, validation_alias=_env("TOP_PAIRS"))

    # ── Summarization ──────────────────────────────────────────────────────────
    sum_max_tokens: int = Field(1024, validation_alias=_env("SUM_MAX_TOKENS"))      # DistilBART input limit
    sum_chunk_tokens: int = Field(512, validation_alias=_env("SUM_CHUNK_TOKENS"))   # target per chunk
    sum_short_words: int = Field(400, validation_alias=_env("SUM_SHORT_WORDS"))     # single pass at or below

    # ── Storage (Phase 1; DECISIONS ADR-006/007) ───────────────────────────────
    # SQLite file, ChromaDB folder and original uploads all live under data_dir.
    data_dir: str = Field("./var", validation_alias=_env("DATA_DIR"))
    # Empty → sqlite:///<data_dir>/cadis.db
    database_url: str = Field("", validation_alias=_env("DATABASE_URL"))
    default_tenant: str = Field("default", validation_alias=_env("DEFAULT_TENANT"))
    default_user: str = Field("local", validation_alias=_env("DEFAULT_USER"))

    # ── Ingestion ──────────────────────────────────────────────────────────────
    max_upload_mb: int = Field(25, validation_alias=_env("MAX_UPLOAD_MB"))
    # Chunks are measured in embedding-model tokens. The effective size is also
    # capped so that contextual header + chunk fits the embedder (MiniLM: 256).
    chunk_tokens: int = Field(200, validation_alias=_env("CHUNK_TOKENS"))
    chunk_overlap_tokens: int = Field(24, validation_alias=_env("CHUNK_OVERLAP"))
    chunk_header_max_tokens: int = Field(40, validation_alias=_env("CHUNK_HEADER_MAX_TOKENS"))
    embed_batch_size: int = Field(32, validation_alias=_env("EMBED_BATCH_SIZE"))

    # ── Retrieval (Phase 2; ADR-009/010/011/028) ───────────────────────────────
    # Prefix added to *queries* only. "auto" = the BGE instruction for BGE
    # English models, nothing otherwise. Set "" to disable.
    emb_query_prefix: str = Field("auto", validation_alias=_env("EMB_QUERY_PREFIX"))
    rerank_model: str = Field("cross-encoder/ms-marco-MiniLM-L-6-v2",
                              validation_alias=_env("RERANK_MODEL"))
    use_reranker: bool = Field(True, validation_alias=_env("USE_RERANKER"))
    retrieve_k: int = Field(50, validation_alias=_env("RETRIEVE_K"))        # per list, before fusion
    rerank_candidates: int = Field(20, validation_alias=_env("RERANK_CANDIDATES"))
    rerank_k: int = Field(8, validation_alias=_env("RERANK_K"))             # chunks returned
    rrf_k: int = Field(60, validation_alias=_env("RRF_K"))
    max_per_document: int = Field(0, validation_alias=_env("MAX_PER_DOCUMENT"))  # 0 = no cap
    section_filter: bool = Field(True, validation_alias=_env("SECTION_FILTER"))
    section_whole_max_tokens: int = Field(400, validation_alias=_env("SECTION_WHOLE_MAX_TOKENS"))
    expand_neighbours: int = Field(1, validation_alias=_env("EXPAND_NEIGHBOURS"))

    # ── LLM for generated answers (Phase 3; ADR-019) ───────────────────────────
    # Empty provider → no LLM → extractive mode only. Providers: "gemini",
    # "groq", or "openai" (any OpenAI-compatible endpoint; needs llm_base_url).
    # The model has no default on purpose: free-tier model names change often,
    # so it must be set explicitly (see README "Generated answers").
    llm_provider: str = Field("", validation_alias=_env("LLM_PROVIDER"))
    llm_model: str = Field("", validation_alias=_env("LLM_MODEL"))
    llm_api_key: SecretStr = Field(SecretStr(""), validation_alias=_env("LLM_API_KEY"))
    llm_base_url: str = Field("", validation_alias=_env("LLM_BASE_URL"))        # overrides the preset
    # Used when the primary is rate-limited, down or times out (free tiers hit limits).
    llm_fallback_provider: str = Field("", validation_alias=_env("LLM_FALLBACK_PROVIDER"))
    llm_fallback_model: str = Field("", validation_alias=_env("LLM_FALLBACK_MODEL"))
    llm_fallback_api_key: SecretStr = Field(SecretStr(""), validation_alias=_env("LLM_FALLBACK_API_KEY"))
    llm_fallback_base_url: str = Field("", validation_alias=_env("LLM_FALLBACK_BASE_URL"))
    llm_timeout_seconds: float = Field(30.0, validation_alias=_env("LLM_TIMEOUT_SECONDS"))
    llm_max_tokens: int = Field(2048, validation_alias=_env("LLM_MAX_TOKENS"))
    llm_temperature: float = Field(0.0, validation_alias=_env("LLM_TEMPERATURE"))
    # When every provider is rate-limited and one says "try again in N s" with
    # N ≤ this, wait once and retry it (free tiers have per-minute limits). 0 = never wait.
    llm_retry_wait_seconds: float = Field(10.0, validation_alias=_env("LLM_RETRY_WAIT_SECONDS"))
    # Characters of source text sent per question (~4 chars/token). Kept small
    # enough for Groq's free-tier tokens-per-minute limit.
    llm_context_chars: int = Field(16000, validation_alias=_env("LLM_CONTEXT_CHARS"))

    # ── Claim verification (Phase 3; ADR-017) ──────────────────────────────────
    # Check 2: an NLI cross-encoder judges whether a claim's quotes entail it.
    # "cross-encoder/nli-deberta-v3-xsmall" is ~4x smaller for low-memory hosts.
    nli_model: str = Field("cross-encoder/nli-deberta-v3-base", validation_alias=_env("NLI_MODEL"))
    verify_nli: bool = Field(True, validation_alias=_env("VERIFY_NLI"))        # false → quote + number checks only
    nli_threshold: float = Field(0.5, validation_alias=_env("NLI_THRESHOLD"))  # entailment probability to pass
    # Evidence checker: one extra LLM call per answer that can only *reject*
    # claims NLI let through (overreach like "designated" → "approved",
    # "would peak" → "cut", wrong comparisons). Fails open: if the call fails,
    # NLI-passed claims are kept.
    verify_llm: bool = Field(True, validation_alias=_env("VERIFY_LLM"))

    # ── Background jobs (ADR-013) ──────────────────────────────────────────────
    run_worker: bool = Field(True, validation_alias=_env("RUN_WORKER"))   # in-process worker
    job_lease_seconds: int = Field(90, validation_alias=_env("JOB_LEASE_SECONDS"))
    job_heartbeat_seconds: int = Field(20, validation_alias=_env("JOB_HEARTBEAT_SECONDS"))
    job_poll_seconds: float = Field(1.0, validation_alias=_env("JOB_POLL_SECONDS"))
    job_recover_seconds: int = Field(30, validation_alias=_env("JOB_RECOVER_SECONDS"))
    job_max_attempts: int = Field(3, validation_alias=_env("JOB_MAX_ATTEMPTS"))

    @property
    def sqlalchemy_url(self) -> str:
        if self.database_url:
            return self.database_url
        path = (Path(self.data_dir) / "cadis.db").resolve()
        return f"sqlite:///{path.as_posix()}"

    @property
    def files_dir(self) -> Path:
        return Path(self.data_dir) / "files"

    @property
    def chroma_dir(self) -> Path:
        return Path(self.data_dir) / "chroma"

    @property
    def cors_origins(self) -> list[str]:
        origins = ["http://localhost:3000", "http://127.0.0.1:3000", "http://localhost:3001"]
        for url in self.frontend_urls.split(","):
            url = url.strip().rstrip("/")
            if url and url not in origins:
                origins.append(url)
        return origins

    @property
    def health_name(self) -> str:
        return f"{self.service_name} v{self.service_version}"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
