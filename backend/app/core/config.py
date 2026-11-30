from pathlib import Path

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Go up three levels from config.py -> core -> app -> .env
PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent.parent
ENV_PATH = PROJECT_ROOT / ".env"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=ENV_PATH,
        env_file_encoding="utf-8",
        case_sensitive=False,
    )

    app_name: str = "FilaMan"
    debug: bool = False

    log_level: str = "INFO"
    log_format: str = "json"
    # Rotating per-worker log files under DATA_DIR/logs (support tickets read them).
    log_to_file: bool = True
    # Override for the log directory; empty = DATA_DIR/logs.
    log_dir: str = ""

    # Default to a file in the project root if not specified in env
    database_url: str = f"sqlite+aiosqlite:///{PROJECT_ROOT}/filaman.db"

    @field_validator("database_url", mode="before")
    @classmethod
    def resolve_relative_db_path(cls, v: str) -> str:
        """Resolve relative sqlite paths against PROJECT_ROOT."""
        if v and v.startswith(("sqlite:///", "sqlite+aiosqlite:///")) and "/./" in v:
            return v.replace("/./", f"/{PROJECT_ROOT}/")
        return v

    admin_email: str | None = None
    admin_password: str | None = None
    admin_display_name: str | None = None
    admin_language: str = "en"
    admin_superadmin: bool = True

    secret_key: str = "change-me-in-production"
    csrf_secret_key: str = "change-me-in-production"

    # Encryption key for OIDC client_secret storage (Fernet, base64-encoded 32 bytes)
    oidc_enc_key: str = ""

    cors_origins: str = ""

    # User-installed plugins directory (auto-detected if empty)
    plugins_dir: str = ""
    mcp_plugin_read_tools: str = ""

    # FilamentDB community database URL for lookup/autocomplete
    filamentdb_url: str = "https://db.filaman.app"

    # Public base URL of the web UI (e.g. https://filaman.example.com or
    # https://example.com/filaman). Used for web_url in API responses; empty = null.
    public_url: str = ""

    @field_validator("public_url", mode="before")
    @classmethod
    def normalize_public_url(cls, v: str | None) -> str:
        v = (v or "").strip().rstrip("/")
        if v and not v.startswith(("http://", "https://")):
            raise ValueError("PUBLIC_URL must start with http:// or https://")
        return v


settings = Settings()


def _resolve_data_dir() -> Path:
    """Resolve the persistent data directory.

    Priority:
    1. /app/data (Docker volume — auto-detected)
    2. PROJECT_ROOT/data (local dev fallback)
    """
    docker_data = Path("/app/data")
    if docker_data.is_dir():
        return docker_data
    local_data = PROJECT_ROOT / "data"
    local_data.mkdir(parents=True, exist_ok=True)
    return local_data


DATA_DIR = _resolve_data_dir()
MANUFACTURER_LOGO_DIR = DATA_DIR / "logos" / "manufacturers"
