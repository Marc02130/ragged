import re

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Fragments of the placeholder secrets shipped in the repository (.env.example,
# deployment guide, former field default). JWT_SECRET also derives the key that
# seals stored provider keys, so a published value must never boot.
_PLACEHOLDER_SECRET_MARKERS = ("changeme", "replaceme", "replacewith", "devonly")


def is_placeholder_secret(value: str) -> bool:
    folded = re.sub(r"[^a-z0-9]", "", value.lower())
    return any(marker in folded for marker in _PLACEHOLDER_SECRET_MARKERS)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(extra="ignore")

    DATABASE_URL: str
    JWT_SECRET: str
    JWT_TTL_SECONDS: int = 604800
    COOKIE_NAME: str = "ragged_session"
    COOKIE_SECURE: bool = False
    COOKIE_SAMESITE: str = "lax"
    COOKIE_PATH: str = "/"
    PUBLIC_ORIGINS: str = "http://localhost:8080,http://localhost:3000"
    CORS_ORIGINS: str = ""
    OPENAI_API_KEY: str = "sk-not-set"
    XAI_API_KEY: str = ""
    ANTHROPIC_API_KEY: str = ""
    OPERATOR_ACCOUNT_EMAIL: str = ""
    LLM_REQUEST_BUDGET_PER_USER: int = 300
    LLM_TOKEN_BUDGET_PER_USER: int = 300_000
    LLM_BUDGET_WINDOW_SECONDS: int = 86400
    OPENAI_CHAT_MODEL: str = "gpt-4o-mini"
    XAI_CHAT_MODEL: str = "grok-4.5"
    XAI_BASE_URL: str = "https://api.x.ai/v1"
    ANTHROPIC_CHAT_MODEL: str = "claude-sonnet-4-5"
    ANTHROPIC_API_URL: str = "https://api.anthropic.com/v1/messages"
    ANTHROPIC_VERSION: str = "2023-06-01"
    OPENAI_TEMPERATURE: float = 0.2
    OPENAI_MAX_TOKENS: int = 1000
    OPENAI_TIMEOUT_SECONDS: int = 60
    EMBEDDING_PROVIDER: str = "local"
    EMBEDDING_MODEL: str = "sentence-transformers/all-MiniLM-L6-v2"
    EMBEDDING_DIM: int = 384
    CHUNK_SIZE: int = 1000
    CHUNK_OVERLAP: int = 200
    MAX_CHUNKS_PER_DOCUMENT: int = 1000
    MAX_CONTENT_CHARS: int = 1_000_000
    MAX_QUERY_CHARS: int = 8000
    MAX_CONVERSATION_ROWS_PER_USER: int = 10_000
    SIMILARITY_THRESHOLD: float = 0.4
    RELATIVE_SCORE_MARGIN: float = 0.15
    WIDE_VECTOR_RESULTS: int = 32
    MAX_VECTOR_RESULTS: int = 8
    MAX_FILE_SIZE: int = 10_485_760
    MAX_FILES_PER_THREAD: int = 20
    MAX_TOTAL_SIZE_PER_THREAD: int = 52_428_800
    MAX_TOTAL_SIZE_PER_USER: int = 1_073_741_824
    MAX_UPLOAD_BODY_BYTES: int = 57_671_680
    # Per API process. Each upload can hold up to MAX_UPLOAD_BODY_BYTES of file data.
    MAX_CONCURRENT_UPLOADS: int = 4
    UPLOAD_SLOT_WAIT_SECONDS: float = 10.0
    # Every route except document upload. Must fit an 8000-character message as UTF-8 JSON.
    MAX_JSON_BODY_BYTES: int = 65_536
    # Host-wide ceilings across every account. Raise them to fit the volumes.
    MAX_GLOBAL_UPLOAD_BYTES: int = 1_073_741_824
    MAX_GLOBAL_FILE_COUNT: int = 10_000
    # Extracted text plus chunk text plus EMBEDDING_DIM float32 values per chunk.
    MAX_GLOBAL_DERIVED_BYTES: int = 1_073_741_824
    UPLOAD_ROOT: str = "/data/uploads"
    BCRYPT_ROUNDS: int = 12
    AUTH_MAX_INFLIGHT_PER_CLIENT: int = 8
    AUTH_MAX_FAILED_LOGINS: int = 8
    AUTH_FAILED_LOGIN_WINDOW_SECONDS: int = 900
    DB_POOL_SIZE: int = 5
    DB_MAX_OVERFLOW: int = 5
    # Separate pool for asking questions, so they never draw on DB_POOL_SIZE.
    DB_QUESTION_POOL_SIZE: int = 5
    # Per API process. Ingest runs on its own threads, never on request workers.
    INGEST_MAX_CONCURRENT: int = 2
    INGEST_MAX_CONCURRENT_PER_USER: int = 1
    # How long an upload response stays open for its already-running ingest.
    INGEST_WAIT_SECONDS: float = 2.0
    # Per API process. Each in-flight question occupies a request worker thread while it
    # waits on the chat provider; keep this well under the 40-thread request pool.
    QUESTION_MAX_CONCURRENT: int = 16
    # A question slot older than this is treated as abandoned (e.g. a crashed process).
    # Must exceed the longest question: four provider calls, each with client retries.
    QUESTION_SLOT_TTL_SECONDS: int = 900

    @model_validator(mode="after")
    def reject_wildcard_origins(self) -> "Settings":
        public = [o.strip() for o in self.PUBLIC_ORIGINS.split(",") if o.strip()]
        if not public or "*" in public:
            raise ValueError("PUBLIC_ORIGINS must be a non-empty allowlist without *")
        cors = [o.strip() for o in self.CORS_ORIGINS.split(",") if o.strip()]
        if "*" in cors:
            raise ValueError("CORS_ORIGINS must not contain *")
        if len(self.JWT_SECRET.strip()) < 32:
            raise ValueError("JWT_SECRET must be at least 32 characters")
        if is_placeholder_secret(self.JWT_SECRET):
            raise ValueError(
                "JWT_SECRET is a published placeholder; set a long random value "
                "(e.g. python -c 'import secrets; print(secrets.token_urlsafe(48))')"
            )
        if self.LLM_BUDGET_WINDOW_SECONDS < 1:
            raise ValueError("LLM_BUDGET_WINDOW_SECONDS must be at least 1")
        if self.INGEST_MAX_CONCURRENT < 1 or self.INGEST_MAX_CONCURRENT_PER_USER < 1:
            raise ValueError("INGEST_MAX_CONCURRENT and INGEST_MAX_CONCURRENT_PER_USER must be >= 1")
        if self.QUESTION_MAX_CONCURRENT < 1 or self.QUESTION_SLOT_TTL_SECONDS < 1:
            raise ValueError("QUESTION_MAX_CONCURRENT and QUESTION_SLOT_TTL_SECONDS must be >= 1")
        if min(
            self.MAX_GLOBAL_UPLOAD_BYTES,
            self.MAX_GLOBAL_FILE_COUNT,
            self.MAX_GLOBAL_DERIVED_BYTES,
        ) < 1:
            raise ValueError("MAX_GLOBAL_* storage ceilings must be >= 1")
        return self

    @property
    def public_origin_list(self) -> list[str]:
        return [o.strip() for o in self.PUBLIC_ORIGINS.split(",") if o.strip()]

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.CORS_ORIGINS.split(",") if o.strip()]


settings = Settings()
