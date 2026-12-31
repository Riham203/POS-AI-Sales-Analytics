"""Application configuration.

Loads environment variables safely from a local ``.env`` file (python-dotenv)
and assembles the database URI.

Database strategy
-----------------
    * If ``DATABASE_URL`` or ``DATABASE_URI`` is set it is used verbatim (production: Neon PostgreSQL
  via SQLAlchemy + psycopg v3, e.g. ``postgresql+psycopg://...?sslmode=require``).
* Otherwise, if ``NEON_HOST`` / ``NEON_USER`` / ``NEON_PASSWORD`` /
  ``NEON_DATABASE`` are set, a ``postgresql+psycopg://`` URL with
  ``sslmode=require`` is assembled from those parts.
* Otherwise a local SQLite file (``instance/phoenix_broast.db``) is used so the
  app and the verification/seed commands run without a remote database.

Money is always handled in integer paise; this file never deals in currency
floats.
"""

import os
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from dotenv import load_dotenv

# Load .env from the project root (where this file lives) safely: existing
# environment variables win over the file, and a missing .env is not fatal.
load_dotenv(Path(__file__).parent / ".env", override=False)

BASE_DIR = Path(__file__).resolve().parent
INSTANCE_DIR = BASE_DIR / "instance"
INSTANCE_DIR.mkdir(exist_ok=True)


def _build_database_uri() -> str:
    """Resolve the SQLAlchemy database URI, preferring an explicit DATABASE_URI.

    Returns a ``postgresql+psycopg://`` URI with SSL when Neon is configured and
    falls back to a local SQLite file otherwise so local verification works.
    """
    # DATABASE_URL is the standard deployment variable; retain DATABASE_URI as
    # a backwards-compatible alias for existing local configurations.
    uri = (os.environ.get("DATABASE_URL") or os.environ.get("DATABASE_URI") or "").strip()
    if uri:
        return _use_neon_pooler(uri)

    host = os.environ.get("NEON_HOST", "").strip()
    user = os.environ.get("NEON_USER", "").strip()
    password = os.environ.get("NEON_PASSWORD", "").strip()
    database = os.environ.get("NEON_DATABASE", "").strip()
    if host and user and password and database:
        # psycopg v3 driver; SSL required for Neon.
        auth = f"{user}:{password}"
        if "@" in host:
            host = host.split("@", 1)[1]
        return _use_neon_pooler(
            f"postgresql+psycopg://{auth}@{host}/{database}"
            f"?sslmode=require"
        )

    # Local development fallback (file-based, no remote DB required).
    return "sqlite:///" + str(INSTANCE_DIR / "phoenix_broast.db")


def _use_neon_pooler(uri: str) -> str:
    """Prefer Neon’s pooled hostname while preserving other connection URLs."""
    parts = urlsplit(uri)
    hostname = parts.hostname or ""
    if not hostname.endswith(".neon.tech"):
        return uri
    labels = hostname.split(".")
    if not labels[0].startswith("ep-") or labels[0].endswith("-pooler"):
        return uri
    labels[0] += "-pooler"
    host_port = ".".join(labels) + (f":{parts.port}" if parts.port else "")
    userinfo = parts.netloc.rsplit("@", 1)[0] + "@" if "@" in parts.netloc else ""
    return urlunsplit((parts.scheme, userinfo + host_port, parts.path, parts.query, parts.fragment))


class Config:
    """Base configuration shared by all environments."""

    # --- core ---
    SECRET_KEY = os.environ.get("SECRET_KEY", "dev-insecure-change-me")
    DEBUG = os.environ.get("FLASK_DEBUG", "0") == "1"
    TESTING = False

    # --- database ---
    SQLALCHEMY_DATABASE_URI = _build_database_uri()
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    # Guard long-running analytics queries against runaway scans.
    SQLALCHEMY_ENGINE_OPTIONS = {
        "pool_pre_ping": True,
        "pool_recycle": 300,
        **({} if SQLALCHEMY_DATABASE_URI.startswith("sqlite") else {
            "pool_size": int(os.environ.get("DB_POOL_SIZE", "5")),
            "max_overflow": int(os.environ.get("DB_MAX_OVERFLOW", "5")),
        }),
    }

    # --- security / forms ---
    WTF_CSRF_ENABLED = os.environ.get("WTF_CSRF_ENABLED", "1") != "0"
    SESSION_COOKIE_SECURE = os.environ.get("SESSION_COOKIE_SECURE", "0") == "1"

    # --- Razorpay (UPI / order verification) ---
    RAZORPAY_KEY_ID = os.environ.get("RAZORPAY_KEY_ID", "")
    RAZORPAY_KEY_SECRET = os.environ.get("RAZORPAY_KEY_SECRET", "")
    RAZORPAY_WEBHOOK_SECRET = os.environ.get("RAZORPAY_WEBHOOK_SECRET", "")

    # Cashfree webhook verification. CASHFREE_SECRET_KEY is an explicit fallback.
    CASHFREE_WEBHOOK_SECRET = os.environ.get("CASHFREE_WEBHOOK_SECRET", "")
    CASHFREE_SECRET_KEY = os.environ.get("CASHFREE_SECRET_KEY", "")

    # --- Gemini AI analytics (read-only) ---
    GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
    GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.0-flash")

    # --- Google Maps (shift-start location preview) ---
    GOOGLE_MAPS_EMBED_KEY = os.environ.get("GOOGLE_MAPS_EMBED_KEY", "")
    GOOGLE_MAPS_API_KEY = os.environ.get("GOOGLE_MAPS_API_KEY", "")

    # --- defaults / display ---
    DEFAULT_CITY = "Mysuru"
    # Maximum rows an AI query may return (row-limit guard).
    AI_MAX_ROWS = 100
    AI_STATEMENT_TIMEOUT_MS = 8000


if Config.SECRET_KEY == "dev-insecure-change-me" and (
    os.environ.get("FLASK_ENV", "").strip().lower() == "production" or not Config.TESTING
):
    raise RuntimeError("Set a strong SECRET_KEY before starting the application outside testing.")
