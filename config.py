"""
final_pipeline/config.py

Startup validation and feature-flag helpers for the production pipeline.
All configuration is read from environment variables — no hardcoded values.
"""
from __future__ import annotations

import os
from pathlib import Path

# ---------------------------------------------------------------------------
# Required env vars — pipeline halts at startup if any are missing
# ---------------------------------------------------------------------------

REQUIRED_ENV_VARS: list[str] = [
    "SUPABASE_URL",
    "SUPABASE_SERVICE_ROLE_KEY",
    "LLM_API_KEY",
    "LLM_PROVIDER",
    "LLM_MODEL",
]


def validate_env() -> None:
    """
    Check that all required environment variables are present.
    Raises EnvironmentError listing every missing variable so the operator
    can fix them all in one go rather than discovering them one at a time.
    """
    missing = [v for v in REQUIRED_ENV_VARS if not os.environ.get(v)]
    if missing:
        raise EnvironmentError(
            f"Missing required environment variable(s): {', '.join(missing)}. "
            "Set them before running the Final Pipeline."
        )


# ---------------------------------------------------------------------------
# XSD path
# ---------------------------------------------------------------------------

_DEFAULT_XSD = "schemas/rea_listing.xsd"


def get_xsd_path() -> str:
    """
    Return the path to the REA XSD schema file.

    Reads REA_XSD_PATH env var, defaulting to 'schemas/rea_listing.xsd'.
    Raises FileNotFoundError if the resolved path does not exist on disk —
    this is a hard startup failure because the Validator node silently skips
    XSD validation when the file is missing.
    """
    path = os.environ.get("REA_XSD_PATH", _DEFAULT_XSD)
    if not Path(path).exists():
        raise FileNotFoundError(
            f"XSD schema file not found at '{path}'. "
            "Deploy schemas/rea_listing.xsd or set REA_XSD_PATH to the correct path."
        )
    return path


# ---------------------------------------------------------------------------
# Feature flags
# ---------------------------------------------------------------------------

def is_emails_enabled() -> bool:
    """Return True unless DISABLE_EMAILS=true."""
    return os.getenv("DISABLE_EMAILS", "false").lower() != "true"


def is_auto_subscription_enabled() -> bool:
    """Return True unless DISABLE_AUTO_SUBSCRIPTION=true."""
    return os.getenv("DISABLE_AUTO_SUBSCRIPTION", "false").lower() != "true"


def is_manual_uploads_enabled() -> bool:
    """Return True unless DISABLE_MANUAL_UPLOADS=true."""
    return os.getenv("DISABLE_MANUAL_UPLOADS", "false").lower() != "true"


def is_sftp_enabled() -> bool:
    """Return True unless DISABLE_SFTP=true."""
    return os.getenv("DISABLE_SFTP", "false").lower() != "true"


def is_phoenix_enabled() -> bool:
    """Return True only when PHOENIX_ENABLED=true (default is false)."""
    return os.getenv("PHOENIX_ENABLED", "false").lower() == "true"
