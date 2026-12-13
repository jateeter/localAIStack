from functools import lru_cache

from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    ollama_base_url: str = "http://localhost:11434"
    qdrant_host: str = "localhost"
    qdrant_port: int = 6333
    redis_url: str = "redis://localhost:4379"

    llm_model: str = "nemotron-3-nano:4b-mlx"
    # The default embedder runs on MLX (registry role default; owner rule
    # RealityEngine_CI#593). Switch with `make model-use ID=<id>`, then re-embed.
    embed_model: str = "embeddinggemma-2:270m"
    # Output dimension of embed_model. Checked against what the model actually
    # returns at startup (core.embeddings.probe_dimension) and against each
    # collection's vector size (core.collections.verify).
    embed_dim: int = 768
    collection_name: str = "localai_docs"
    # Reconcile data/health/documents into collection_name and
    # health_collection_name at startup, so a fresh install answers from a
    # corpus rather than an empty index (core/rag_seed.py).
    rag_seed_on_startup: bool = True

    # Model registry (config/models.registry.json). Empty = auto-resolve; see
    # core.model_registry.registry_path for the search order.
    models_registry_path: str = ""

    # RAG retrieval
    retrieval_top_k: int = 5
    retrieval_score_threshold: float = 0.4

    # LangGraph
    graph_recursion_limit: int = 25
    # The rewrites after which the RAG graph generates anyway when no engine
    # routes it; the RE machine's own maximum (core/reality_bridge.py).
    rag_max_rewrites: int = 2

    # Reality Engine stack URLs (PE = Perception Engine, RE = Reality Engine)
    # Docker: set to http://host.docker.internal:<port>
    # Local dev: http://localhost:<port>
    pe_url: str = "http://localhost:3004"
    re_url: str = "http://localhost:3000"

    # Personal health domain
    # Separate Qdrant collection for health knowledge documents.
    health_collection_name: str = "health_docs"
    # Set HEALTH_CONTEXT_ENABLED=true to automatically inject the current health
    # state into every chat system prompt. Can also be enabled per-request via
    # ChatRequest.health_context=true or the X-Health-Context: enabled header.
    health_context_enabled: bool = False
    # Seconds between HealthKit scope reconciliations against each running PE
    # (core/health_scope.py). 0 disables the follower.
    health_scope_interval_s: float = 30.0

    log_level: str = "info"

    class Config:
        env_file = ".env"
        extra = "ignore"  # tolerate env vars from other services (WEBUI_SECRET_KEY, etc.)


@lru_cache
def get_settings() -> Settings:
    return Settings()
