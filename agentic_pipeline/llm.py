"""Shared LLM factory — avoids import-time credential errors."""
from __future__ import annotations

import logging
import os
import time

logger = logging.getLogger(__name__)


def get_llm(temperature: float = 0.0, max_output_tokens: int | None = None):
    """Return a configured LLM instance based on LLM_PROVIDER env var."""
    model = os.environ["LLM_MODEL"]
    provider = os.environ.get("LLM_PROVIDER", "google")
    if provider == "google":
        from langchain_google_genai import ChatGoogleGenerativeAI
        kwargs: dict = {
            "model": model,
            "google_api_key": os.environ["LLM_API_KEY"],
            "temperature": temperature,
            "timeout": int(os.environ.get("LLM_REQUEST_TIMEOUT", "120")),
            "max_output_tokens": max_output_tokens or int(os.environ.get("LLM_MAX_OUTPUT_TOKENS", "16384")),
        }
        # thinking_budget=0 disables extended thinking on models that support it.
        # Only apply when the model name suggests thinking support; otherwise the
        # API returns a 400 "unknown field" error that silently kills every listing.
        _thinking_models = ("thinking", "2.5", "3.", "3-")
        if any(tok in model.lower() for tok in _thinking_models):
            kwargs["thinking_budget"] = 0
        return ChatGoogleGenerativeAI(**kwargs)
    from langchain_openai import ChatOpenAI
    openai_kwargs: dict = {"model": model, "api_key": os.environ["LLM_API_KEY"], "temperature": temperature}
    if max_output_tokens:
        openai_kwargs["max_tokens"] = max_output_tokens
    return ChatOpenAI(**openai_kwargs)


def invoke_with_retry(fn, *args, max_retries: int = 5, **kwargs):
    """
    Call fn(*args, **kwargs) with exponential backoff on rate-limit and transient errors.
    Retries up to max_retries times on 429 / ResourceExhausted / 503 / timeout / DNS errors.
    Raises the last exception if all retries are exhausted.
    """
    import random
    last_exc = None
    for attempt in range(max_retries):
        try:
            return fn(*args, **kwargs)
        except Exception as exc:
            err = str(exc).lower()
            is_transient = (
                "429" in err
                or "rate" in err
                or "quota" in err
                or "resourceexhausted" in err
                or "too many requests" in err
                or "503" in err
                or "service unavailable" in err
                or "overloaded" in err
                or "timeout" in err
                or "timed out" in err
                or "connection" in err
                or "name resolution" in err      # [Errno -3] Temporary failure in name resolution
                or "errno -3" in err             # DNS failure numeric code
                or "errno -2" in err             # NXDOMAIN
                or "server disconnected" in err
                or "remotedisconnected" in err
                or "network" in err
                or "socket" in err
                or "eof occurred" in err
                or "broken pipe" in err
            )
            if is_transient and attempt < max_retries - 1:
                # Exponential backoff with jitter: base 5s, max ~60s
                base_wait = 5 * (2 ** attempt)
                wait = min(base_wait, 60) + random.uniform(0, 3)
                logger.warning(
                    "LLM transient error (attempt %d/%d) — retrying in %.1fs: %s",
                    attempt + 1, max_retries, wait, exc,
                )
                time.sleep(wait)
                last_exc = exc
                continue
            raise
    raise last_exc  # type: ignore[misc]
