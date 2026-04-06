"""
Tests for final_pipeline/config.py

Covers:
  Property 2  — Required env vars enforced (validate_env raises on any missing var)
  Property 10 — XSD path check halts on missing file
  Property 3  — Telemetry disabled when PHOENIX_ENABLED != "true"

Uses Hypothesis for property-based tests (min 100 examples each).
"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

# ---------------------------------------------------------------------------
# Helpers to import config with a clean env each time
# ---------------------------------------------------------------------------

def _import_config():
    """Re-import config so module-level reads pick up patched env."""
    import importlib
    import final_pipeline.config as cfg
    importlib.reload(cfg)
    return cfg


# ---------------------------------------------------------------------------
# Property 2: Required env vars enforced
# Feature: final-pipeline, Property 2: Required env vars enforced
# Validates: Requirements 2.4
# ---------------------------------------------------------------------------

REQUIRED = [
    "SUPABASE_URL",
    "SUPABASE_SERVICE_ROLE_KEY",
    "LLM_API_KEY",
    "LLM_PROVIDER",
    "LLM_MODEL",
]


@given(
    missing=st.lists(
        st.sampled_from(REQUIRED),
        min_size=1,
        max_size=len(REQUIRED),
        unique=True,
    )
)
@settings(max_examples=100)
def test_validate_env_raises_on_missing_vars(missing):
    """
    # Feature: final-pipeline, Property 2: Required env vars enforced
    For any non-empty subset of required vars that are absent,
    validate_env() must raise EnvironmentError naming the missing vars.
    """
    saved = {v: os.environ.pop(v, None) for v in REQUIRED}
    try:
        # Set all to dummy, then remove the chosen subset
        for var in REQUIRED:
            os.environ[var] = "dummy_value"
        for var in missing:
            os.environ.pop(var, None)

        from final_pipeline.config import validate_env
        with pytest.raises(EnvironmentError) as exc_info:
            validate_env()

        error_msg = str(exc_info.value)
        for var in missing:
            assert var in error_msg, f"EnvironmentError should mention '{var}'"
    finally:
        # Restore original env
        for var in REQUIRED:
            os.environ.pop(var, None)
        for var, val in saved.items():
            if val is not None:
                os.environ[var] = val


def test_validate_env_passes_when_all_present(monkeypatch):
    """validate_env() must not raise when all required vars are set."""
    for var in REQUIRED:
        monkeypatch.setenv(var, "dummy_value")
    from final_pipeline.config import validate_env
    validate_env()  # should not raise


# ---------------------------------------------------------------------------
# Property 10: XSD path check halts on missing file
# Feature: final-pipeline, Property 10: XSD path check halts on missing file
# Validates: Requirements 10.1, 10.2
# ---------------------------------------------------------------------------

@given(path=st.text(
    min_size=1,
    max_size=200,
    alphabet=st.characters(blacklist_categories=("Cs",), blacklist_characters="\x00"),
).filter(lambda p: not Path(p).exists()))
@settings(max_examples=100)
def test_get_xsd_path_raises_for_nonexistent_file(path):
    """
    # Feature: final-pipeline, Property 10: XSD path check halts on missing file
    For any path string that does not correspond to an existing file,
    get_xsd_path() must raise FileNotFoundError.
    """
    saved = os.environ.pop("REA_XSD_PATH", None)
    try:
        os.environ["REA_XSD_PATH"] = path
        from final_pipeline.config import get_xsd_path
        with pytest.raises(FileNotFoundError):
            get_xsd_path()
    finally:
        os.environ.pop("REA_XSD_PATH", None)
        if saved is not None:
            os.environ["REA_XSD_PATH"] = saved


def test_get_xsd_path_returns_path_when_file_exists(monkeypatch):
    """get_xsd_path() must return the path when the file exists on disk."""
    with tempfile.NamedTemporaryFile(suffix=".xsd", delete=False) as f:
        tmp_path = f.name
    try:
        monkeypatch.setenv("REA_XSD_PATH", tmp_path)
        from final_pipeline.config import get_xsd_path
        result = get_xsd_path()
        assert result == tmp_path
    finally:
        os.unlink(tmp_path)


def test_get_xsd_path_defaults_to_schemas_dir(monkeypatch):
    """When REA_XSD_PATH is not set, default is 'schemas/rea_listing.xsd'."""
    monkeypatch.delenv("REA_XSD_PATH", raising=False)
    # The default path may or may not exist; we just check the default value is used
    from final_pipeline import config
    import importlib
    importlib.reload(config)
    # If the default file exists, it should return it; if not, FileNotFoundError
    default = "schemas/rea_listing.xsd"
    if Path(default).exists():
        result = config.get_xsd_path()
        assert result == default
    else:
        with pytest.raises(FileNotFoundError) as exc_info:
            config.get_xsd_path()
        assert default in str(exc_info.value)


# ---------------------------------------------------------------------------
# Property 3: Telemetry disabled when PHOENIX_ENABLED != "true"
# Feature: final-pipeline, Property 3: Telemetry disabled when PHOENIX_ENABLED=false
# Validates: Requirements 2.5, 3.1, 3.2
# ---------------------------------------------------------------------------

_NON_TRUE_VALUES = st.one_of(
    st.just("false"),
    st.just("FALSE"),
    st.just("0"),
    st.just(""),
    st.just("no"),
    st.none().map(lambda _: None),  # env var absent
)


@given(phoenix_val=_NON_TRUE_VALUES)
@settings(max_examples=100)
def test_is_phoenix_enabled_false_for_non_true_values(phoenix_val):
    """
    # Feature: final-pipeline, Property 3: Telemetry disabled when PHOENIX_ENABLED=false
    For any PHOENIX_ENABLED value that is not exactly "true",
    is_phoenix_enabled() must return False.
    """
    saved = os.environ.pop("PHOENIX_ENABLED", None)
    try:
        if phoenix_val is None:
            os.environ.pop("PHOENIX_ENABLED", None)
        else:
            os.environ["PHOENIX_ENABLED"] = phoenix_val
        from final_pipeline.config import is_phoenix_enabled
        assert is_phoenix_enabled() is False
    finally:
        os.environ.pop("PHOENIX_ENABLED", None)
        if saved is not None:
            os.environ["PHOENIX_ENABLED"] = saved


def test_is_phoenix_enabled_true_only_for_true(monkeypatch):
    """is_phoenix_enabled() returns True only when PHOENIX_ENABLED='true'."""
    monkeypatch.setenv("PHOENIX_ENABLED", "true")
    from final_pipeline.config import is_phoenix_enabled
    assert is_phoenix_enabled() is True


# ---------------------------------------------------------------------------
# Feature flag helpers — is_emails_enabled / is_auto_subscription_enabled
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("val,expected", [
    ("true", False),
    ("TRUE", False),
    ("True", False),
    ("false", True),
    ("FALSE", True),
    (None, True),  # absent → enabled
])
def test_is_emails_enabled(val, expected, monkeypatch):
    if val is None:
        monkeypatch.delenv("DISABLE_EMAILS", raising=False)
    else:
        monkeypatch.setenv("DISABLE_EMAILS", val)
    from final_pipeline.config import is_emails_enabled
    assert is_emails_enabled() is expected


@pytest.mark.parametrize("val,expected", [
    ("true", False),
    ("TRUE", False),
    ("false", True),
    (None, True),
])
def test_is_auto_subscription_enabled(val, expected, monkeypatch):
    if val is None:
        monkeypatch.delenv("DISABLE_AUTO_SUBSCRIPTION", raising=False)
    else:
        monkeypatch.setenv("DISABLE_AUTO_SUBSCRIPTION", val)
    from final_pipeline.config import is_auto_subscription_enabled
    assert is_auto_subscription_enabled() is expected
