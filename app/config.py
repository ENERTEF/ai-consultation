from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql://enertef:enertef@localhost:5432/enertef"

    # LLM provider selection. Default "stub" requires no credentials and is
    # safe for CI. Set to "llamacpp" with LLAMACPP_BASE_URL for a real model.
    llm_provider: str = "stub"
    # Self-hosted llama.cpp server. Used when llm_provider="llamacpp".
    llamacpp_base_url: str = "http://localhost:8080/v1"  # llama-server's default port; set your server's URL
    llamacpp_model: str = "unsloth/Qwen3.6-35B-A3B:Q4_K_XL"

    # Dense (embedding) search, combined with full-text into hybrid retrieval.
    # Empty URL = off: full-text + facets only, deterministic (CI default).
    embedding_base_url: str = ""
    embedding_model: str = "embeddinggemma-2"
    # Rows with cosine similarity below this are dropped, so off-topic queries
    # return nothing. Calibrated on data/eval_retrieval.json (docs/retrieval.md).
    dense_min_similarity: float = 0.65

    # Auth mode: "stub" for development (reads X-Debug-Sub header),
    # "keycloak" for production (validates RS256 JWTs from Keycloak).
    auth_mode: str = "stub"
    keycloak_issuer: str = ""
    keycloak_audience: str = "enertef-recommender"
    keycloak_jwks_url: str = ""

    # Deployment environment. Set to "production" to enable startup guards.
    env: str = "development"
    # Demo switch: give anonymous users LLM extraction and explanations too.
    # Off by default: anonymous users get the retrieved list only.
    anonymous_llm: bool = False

    # How LLM-path chat turns are answered: "pipeline" (extract hints, retrieve,
    # explain) or "agent" (the LLM calls read-only catalogue tools; falls back
    # to the pipeline on any failure). See app/agent.py.
    reasoning_mode: str = "pipeline"
    agent_max_steps: int = 4  # tool calls per turn before the agent must answer

    # "text" for development, "json" (one object per line) for log aggregation.
    log_format: str = "text"

    # Keycloak realm role that may approve/reject submissions. Empty string =
    # nobody can moderate (fail closed). Never defaults to "everyone".
    moderator_role: str = "enertef-moderator"

    # Rate limits per caller (authenticated subject, else client IP). 0 = off.
    # Chat drives LLM cost; submissions fill the moderation queue.
    rate_limit_chat_per_minute: int = 20
    rate_limit_submissions_per_hour: int = 10
    rate_limit_profile_writes_per_hour: int = 30


settings = Settings()
