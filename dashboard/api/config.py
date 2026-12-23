import base64
import binascii
import os
import re
from dataclasses import dataclass
from typing import List


REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir, os.pardir))
DEV_SECRET_KEY = "dev-dashboard-insecure-secret"


@dataclass
class DashboardSettings:
    host: str
    port: int
    admin_password: str
    secret_key: str
    allowed_origins: List[str]
    env_file: str
    readonly: bool
    public: bool
    db_path: str
    chroma_dir: str
    logs_dir: str
    docs_roots: List[str]
    audit_log_path: str
    sync_status_path: str
    web_dist: str
    prompts_file: str


ENV_WHITELIST = [
    "ARTETA_MAGPIE_URL",
    "DEEPSEEK_TEMPERATURE",
    "FOOTBALL_API_TOKEN",
    "IMAGE_API_KEY",
    "IMAGE_API_URL",
    "IMAGE_MODEL",
    "VISION_TIMEOUT",
    "ARTETA_GROKSEARCH_API_URL",
    "ARTETA_GROKSEARCH_API_KEY",
    "ARTETA_GROKSEARCH_TIMEOUT",
    "ARTETA_X_FETCH_API_URL",
    "ARTETA_X_FETCH_API_KEY",
]


def _split_origins(value: str) -> List[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


def _env_bool(name: str, default: str = "false") -> bool:
    return os.environ.get(name, default).lower() == "true"


def get_settings() -> DashboardSettings:
    env_file = os.environ.get("DASHBOARD_ENV_FILE", os.path.join(REPO_ROOT, ".env"))
    return DashboardSettings(
        host=os.environ.get("DASHBOARD_HOST", "127.0.0.1"),
        port=int(os.environ.get("DASHBOARD_PORT", "8765")),
        admin_password=os.environ.get("DASHBOARD_ADMIN_PASSWORD", ""),
        secret_key=os.environ.get("DASHBOARD_SECRET_KEY", ""),
        allowed_origins=_split_origins(os.environ.get("DASHBOARD_ALLOWED_ORIGINS", "http://localhost:5173")),
        env_file=env_file,
        readonly=_env_bool("DASHBOARD_READONLY"),
        public=_env_bool("DASHBOARD_PUBLIC"),
        db_path=os.environ.get("ARTETA_DB_PATH", os.path.join(REPO_ROOT, "arsenal_data.db")),
        chroma_dir=os.environ.get("ARTETA_CHROMA_DIR", os.path.join(REPO_ROOT, "chroma_db")),
        logs_dir=os.environ.get("DASHBOARD_LOGS_DIR", os.path.join(REPO_ROOT, "logs")),
        docs_roots=[os.path.join(REPO_ROOT, "Docs"), os.path.join(REPO_ROOT, "knowledge_base")],
        audit_log_path=os.path.join(REPO_ROOT, "logs", "dashboard_audit.log"),
        sync_status_path=os.environ.get("DASHBOARD_SYNC_STATUS_PATH", os.path.join(REPO_ROOT, "data", "ecs_sync_status.json")),
        web_dist=os.environ.get("DASHBOARD_WEB_DIST", os.path.join(REPO_ROOT, "dashboard", "web", "dist")),
        prompts_file=os.environ.get("ARTETA_PROMPTS_FILE", os.path.join(REPO_ROOT, "config", "prompts.json")),
    )


def validate_public_settings(settings: DashboardSettings) -> None:
    if settings.public and not settings.secret_key:
        raise RuntimeError("DASHBOARD_SECRET_KEY is required when DASHBOARD_PUBLIC=true")
    if settings.public and settings.secret_key == DEV_SECRET_KEY:
        raise RuntimeError("DASHBOARD_SECRET_KEY must not use the development fallback when DASHBOARD_PUBLIC=true")


def is_generated_signing_secret(secret: str) -> bool:
    if not isinstance(secret, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43,128}", secret):
        return False
    try:
        decoded = base64.b64decode(secret + "=" * (-len(secret) % 4), altchars=b"-_", validate=True)
        known_weak = {b"0123456789abcdef" * 2, bytes(range(32)), b"abcdefghijklmnopqrstuvwxyzABCDEF"}
        return (
            len(decoded) >= 32
            and len(set(decoded)) >= 12
            and not re.search(r"(.)\1{5,}", secret)
            and decoded not in known_weak
            and base64.urlsafe_b64encode(decoded).decode("ascii").rstrip("=") == secret
            and not any(word in secret.lower() for word in ("changeme", "change-me", "secret", "password"))
        )
    except (ValueError, binascii.Error):
        return False
