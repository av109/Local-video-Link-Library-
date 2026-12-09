"""
Application configuration and path definitions.
All paths use pathlib.Path so they work cleanly on Windows.
"""

import json
import secrets
from pathlib import Path

# Project root directory (one level above /app)
BASE_DIR = Path(__file__).resolve().parent.parent
APP_DIR = BASE_DIR / "app"
TEMPLATES_DIR = APP_DIR / "templates"
STATIC_DIR = APP_DIR / "static"

# Data directories (database and locally saved thumbnails)
DATA_DIR = BASE_DIR / "data"
THUMBS_DIR = DATA_DIR / "thumbs"
DOWNLOADS_DIR = DATA_DIR / "downloads"
DB_PATH = DATA_DIR / "library.db"
CONFIG_PATH = BASE_DIR / "config.json"
SECRET_PATH = DATA_DIR / ".session_secret"

# Security: always bind to localhost only, never 0.0.0.0
LOCAL_HOST = "127.0.0.1"
DEFAULT_PORT = 8000


def ensure_directories() -> None:
    """Create data, thumbnail, and default download folders if they do not exist yet."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    THUMBS_DIR.mkdir(parents=True, exist_ok=True)
    DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)


def _default_config() -> dict:
    return {
        "pin_or_password": "",
        "host": LOCAL_HOST,
        "port": DEFAULT_PORT,
        "download_dir": str(DOWNLOADS_DIR),
        "default_quality": "best",
        "link_check_schedule": "off",
        "last_scheduled_link_check": "",
        "trash_retention_days": 30,
        "api_token": secrets.token_urlsafe(24),
    }


def load_config() -> dict:
    """Load user settings from config.json, creating/updating defaults if missing."""
    defaults = _default_config()
    if not CONFIG_PATH.exists():
        CONFIG_PATH.write_text(json.dumps(defaults, indent=4), encoding="utf-8")
        return defaults

    try:
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return defaults

    port = data.get("port", DEFAULT_PORT)
    if not isinstance(port, int) or not (1024 <= port <= 65535):
        port = DEFAULT_PORT

    retention = data.get("trash_retention_days", 30)
    if not isinstance(retention, int) or retention < 1:
        retention = 30

    schedule = str(data.get("link_check_schedule", "off") or "off")
    if schedule not in ("off", "weekly", "monthly"):
        schedule = "off"

    api_token = str(data.get("api_token", "") or "").strip()
    changed = False
    if not api_token:
        api_token = secrets.token_urlsafe(24)
        changed = True

    cfg = {
        "pin_or_password": str(data.get("pin_or_password", "") or ""),
        "host": LOCAL_HOST,
        "port": port,
        "download_dir": str(data.get("download_dir") or str(DOWNLOADS_DIR)),
        "default_quality": str(data.get("default_quality") or "best"),
        "link_check_schedule": schedule,
        "last_scheduled_link_check": str(data.get("last_scheduled_link_check", "") or ""),
        "trash_retention_days": retention,
        "api_token": api_token,
    }
    if changed:
        CONFIG_PATH.write_text(json.dumps(cfg, indent=4), encoding="utf-8")
    return cfg


def save_config(updates: dict) -> dict:
    """Persist updated settings to config.json while enforcing localhost-only binding."""
    cfg = load_config()
    cfg.update(updates)
    cfg["host"] = LOCAL_HOST
    CONFIG_PATH.write_text(json.dumps(cfg, indent=4), encoding="utf-8")
    return cfg


def get_session_secret() -> str:
    """Return a persistent local secret key for signing the session cookie."""
    ensure_directories()
    if SECRET_PATH.exists():
        secret = SECRET_PATH.read_text(encoding="utf-8").strip()
        if secret:
            return secret
    secret = secrets.token_hex(32)
    SECRET_PATH.write_text(secret, encoding="utf-8")
    return secret
