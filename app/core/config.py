from pydantic_settings import BaseSettings
from typing import Optional

class Settings(BaseSettings):
    # App
    APP_NAME: str = "Dunemachines File Server"
    VERSION: str = "1.0.0"
    DEBUG: bool = False
    DOCS_ENABLED: bool = True  # serves the public REST API docs at /api/docs
    PORT: int = 8007

    # Database
    DATABASE_URL: str

    # omnius_db (dunemachines_backend) — read-only, live org_id resolution.
    # Optional: resolve_identity() fails open to the token's org_id claim
    # (or per-user derivation) when unset or unreachable.
    OMNIUS_DB_URL: Optional[str] = None

    # Shared secret for calls from our own services on this host; empty refuses them all
    INTERNAL_SECRET: str = ""

    # Redis
    REDIS_URL: str = "redis://localhost:6379/2"
    # Redis where duniverse-backend writes auth:sid_revoked:<sid> when a device session is signed out.
    AUTH_REVOKE_REDIS_URL: str = "redis://localhost:6379/0"

    # Storage (MinIO/S3)
    STORAGE_ENDPOINT: str = "http://localhost:9000"
    STORAGE_ACCESS_KEY: str
    STORAGE_SECRET_KEY: str
    STORAGE_BUCKET: str = "dunemachines-files"
    STORAGE_REGION: str = "us-east-1"
    STORAGE_PUBLIC_ENDPOINT: str = "http://localhost:9000"

    # Auth
    JWT_SECRET: str
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60 * 24 * 7  # 7 days

    # Duniverse integration
    DUNIVERSE_JWT_SECRET: str

    # Qdrant
    # 2026-09-18 production bug fix: this default pointed at a
    # non-localhost address (76.13.17.48) that is not reachable from this
    # host and was never the actual canonical Qdrant instance -- it
    # shadowed the correct value in .env too (a duplicate QDRANT_URL key,
    # with this exact same wrong value as the last/winning line). Proven
    # canonical destination: 127.0.0.1:7333 (qdrant_system) -- its
    # fileserver_assets_<org_id[:8]> collections already exist there,
    # matching this app's own _collection_name() naming convention exactly
    # (app/services/search/indexer.py). ~89% of this app's "ready" assets
    # (1385 of 1555, across 142 of 144 orgs) had no Qdrant embedding at all
    # as a result -- confirmed by cross-referencing Postgres asset counts
    # against actual Qdrant point counts, not just recent log volume.
    QDRANT_URL: str = "http://127.0.0.1:7333"
    QDRANT_API_KEY: Optional[str] = None

    # Public web app base URL — used to build shareable presentation-link
    # URLs (https://{PUBLIC_APP_URL}/p/{token}). No existing setting covered
    # this (STORAGE_PUBLIC_ENDPOINT is the CDN/object-storage domain, not
    # the web app).
    PUBLIC_APP_URL: str = "https://app.dunemachines.com"

    # Browser origins permitted to use credentialed API requests. Keep this
    # explicit: an empty value means no browser origins, and wildcards are
    # rejected because they cannot be combined safely with credentials.
    CORS_ALLOWED_ORIGINS: str = (
        "https://dunemachines.com,https://www.dunemachines.com,"
        "https://app.dunemachines.com,http://localhost:5173,http://localhost:4173"
    )

    # File limits
    MAX_FILE_SIZE_MB: int = 500
    ALLOWED_MIME_TYPES: list = []

    # Mistral
    MISTRAL_API_KEY: str
    RATE_LIMIT_SEARCH: int = 60  # per minute
    RATE_LIMIT_UPLOAD: int = 20  # per minute

    # GitHub App
    GITHUB_APP_ID: str = "3765696"
    GITHUB_APP_PRIVATE_KEY: str = ""
    GITHUB_WEBHOOK_SECRET: str
    GITHUB_CLIENT_ID: str
    GITHUB_CLIENT_SECRET: str
    # App user ids allowed to use the shared GitHub App installation, comma separated. Empty means nobody.
    GITHUB_CONNECTOR_USER_IDS: str = ""

    @property
    def github_connector_user_ids(self) -> set[str]:
        """The user ids in GITHUB_CONNECTOR_USER_IDS."""
        return {part.strip() for part in self.GITHUB_CONNECTOR_USER_IDS.split(",") if part.strip()}

    class Config:
        env_file = ".env"

    @property
    def github_private_key(self) -> str:
        try:
            with open("/etc/dunemachines/github_private_key.pem", "r") as f:
                return f.read()
        except FileNotFoundError:
            return self.GITHUB_APP_PRIVATE_KEY

    @property
    def cors_allowed_origins(self) -> list[str]:
        """Return validated explicit browser origins from configuration."""
        from urllib.parse import urlsplit

        origins = []
        for raw in self.CORS_ALLOWED_ORIGINS.split(","):
            origin = raw.strip().rstrip("/")
            if not origin:
                continue
            parsed = urlsplit(origin)
            if (
                origin == "*"
                or parsed.scheme not in {"http", "https"}
                or not parsed.netloc
                or parsed.path
                or parsed.query
                or parsed.fragment
                or parsed.username
                or parsed.password
            ):
                raise ValueError("CORS_ALLOWED_ORIGINS must contain explicit HTTP(S) origins")
            if origin not in origins:
                origins.append(origin)
        return origins

def qdrant_requires_api_key(qdrant_url: str) -> bool:
    """True if `qdrant_url` isn't one of the addresses treated as safe to
    reach without an API key (localhost/127.0.0.1/a unix socket) — a
    pure, directly-testable predicate for the startup guard below."""
    is_local = (
        "localhost" in qdrant_url
        or "127.0.0.1" in qdrant_url
        or qdrant_url.startswith("unix://")
    )
    return not is_local


settings = Settings()

# Finding #8 (security audit, 2026-08), revised to hard-fail: confirmed via
# live netstat that Qdrant is genuinely reachable on a non-localhost
# address with no auth — a warning wasn't enough once that was verified,
# not just theoretical.
if qdrant_requires_api_key(settings.QDRANT_URL) and not settings.QDRANT_API_KEY:
    raise RuntimeError(
        "QDRANT_URL is non-localhost but QDRANT_API_KEY is unset — Qdrant is exposed without auth"
    )
