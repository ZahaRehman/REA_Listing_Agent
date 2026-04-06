import os
import time
import json
import random
import asyncio
import requests
import httpx
from typing import List, Dict, Any, Optional, Tuple, Union

# You can swap this for your own logger
import logging
logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)


class GCPMLService:
    """
    Minimal, multiprocessing-friendly client for Google Gemini via REST.
    - Retries with exponential backoff on 429/5xx + network errors
    - Sync and async methods with shared httpx.AsyncClient support
    - JSON or text responses (controlled by response_format)
    - Accepts either a prompt string or OpenAI-like messages[] and maps to Gemini format

    Env:
        GCP_API_KEY     -> your Google Generative Language API key
    """

    def __init__(
        self,
        model_name: str = "gemini-2.5-flash-lite",
        api_key: Optional[str] = None,
        default_mime: Optional[str] = None,
    ):
        self.api_key = api_key or os.getenv("GCP_API_KEY")
        if not self.api_key:
            raise ValueError("GCP_API_KEY is not set.")

        self.model = model_name
        # If you commonly want JSON back from the model, set default_mime="application/json"
        self.default_mime = default_mime

        # Base REST endpoint (v1beta is the current public surface for Gemini family)
        self.base_url = f"https://generativelanguage.googleapis.com/v1beta/models/{self.model}:generateContent"

    # -----------------------
    # Public helpers
    # -----------------------

    def count_tokens(self, *_args, **_kwargs) -> int:
        """
        Token counting for Gemini isn't exposed via a public stable tokenizer like tiktoken.
        Return 0 to avoid misleading numbers, or implement your own heuristic if you must.
        """
        return 0

    # -----------------------
    # Core call (sync)
    # -----------------------

    def call_llm(
        self,
        *,
        prompt: Optional[str] = None,
        messages: Optional[List[Dict[str, Any]]] = None,  # OpenAI-style [{"role": "user"/"assistant", "content": "..."}]
        response_format: str = "text",   # "text" | "json"
        temperature: float = 0.7,
        max_output_tokens: int = 4096,
        top_p: Optional[float] = None,
        top_k: Optional[int] = None,
        call_type: str = "gcp_llm_call",
        max_retries: int = 10,
        backoff_start: float = 10.0,
        backoff_cap: float = 120.0,
        timeout: int = 120,
        extra_generation_config: Optional[Dict[str, Any]] = None,
        extra_safety_settings: Optional[List[Dict[str, Any]]] = None,
    ) -> Tuple[str, Dict[str, Any]]:
        """
        Returns: (content_text, meta_dict)
        - content_text: the model's text (JSON string if response_format='json')
        - meta_dict: {type, model, usage (if any), raw (optional raw response)}
        """
        payload = self._build_payload(
            prompt=prompt,
            messages=messages,
            response_format=response_format,
            temperature=temperature,
            max_output_tokens=max_output_tokens,
            top_p=top_p,
            top_k=top_k,
            extra_generation_config=extra_generation_config,
            extra_safety_settings=extra_safety_settings,
        )

        params = {"key": self.api_key}
        headers = {"Content-Type": "application/json"}

        backoff = backoff_start
        for attempt in range(1, max_retries + 1):
            try:
                r = requests.post(
                    self.base_url,
                    params=params,
                    headers=headers,
                    json=payload,
                    timeout=timeout,
                )

                if r.status_code in (429, 500, 502, 503, 504):
                    if attempt < max_retries:
                        wait = self._retry_after_or_backoff(r.headers.get("Retry-After"), backoff)
                        logger.warning(
                            f"[{call_type}] HTTP {r.status_code}; retrying in {wait:.2f}s "
                            f"(attempt {attempt}/{max_retries})"
                        )
                        time.sleep(wait)
                        backoff = min(backoff * 1.5, backoff_cap)
                        continue
                    else:
                        body_excerpt = (r.text or "")[:500]
                        logger.error(f"[{call_type}] HTTP {r.status_code} after {attempt} attempts: {body_excerpt}")
                        r.raise_for_status()

                r.raise_for_status()
                result = r.json()
                content_text = self._extract_text(result)
                return content_text, {
                    "type": call_type,
                    "model": self.model,
                    "usage": self._extract_usage(result),  # Gemini usage is limited in public API; may be empty
                    "raw": result,
                }

            except (requests.Timeout, requests.ConnectionError) as e:
                if attempt < max_retries:
                    wait = backoff
                    logger.warning(
                        f"[{call_type}] network error: {e}. Retrying in {wait:.2f}s "
                        f"(attempt {attempt}/{max_retries})"
                    )
                    time.sleep(wait)
                    backoff = min(backoff * 1.5, backoff_cap)
                    continue
                logger.error(f"[{call_type}] network error, giving up after {attempt} attempts: {e}")
                raise

            except requests.HTTPError:
                raise

            except Exception as e:
                logger.error(f"[{call_type}] unexpected error: {e}")
                raise

        raise RuntimeError(f"[{call_type}] exhausted retries without success")

    # -----------------------
    # Core call (async)
    # -----------------------

    async def call_llm_async(
        self,
        *,
        prompt: Optional[str] = None,
        messages: Optional[List[Dict[str, Any]]] = None,
        response_format: str = "text",   # "text" | "json"
        temperature: float = 0.7,
        max_output_tokens: int = 4096,
        top_p: Optional[float] = None,
        top_k: Optional[int] = None,
        call_type: str = "gcp_llm_call_async",
        max_retries: int = 10,
        backoff_start: float = 10.0,
        backoff_cap: float = 120.0,
        client: Optional[httpx.AsyncClient] = None,
        timeout: int = 120,
        extra_generation_config: Optional[Dict[str, Any]] = None,
        extra_safety_settings: Optional[List[Dict[str, Any]]] = None,
    ) -> Tuple[str, Dict[str, Any]]:
        payload = self._build_payload(
            prompt=prompt,
            messages=messages,
            response_format=response_format,
            temperature=temperature,
            max_output_tokens=max_output_tokens,
            top_p=top_p,
            top_k=top_k,
            extra_generation_config=extra_generation_config,
            extra_safety_settings=extra_safety_settings,
        )

        params = {"key": self.api_key}
        headers = {"Content-Type": "application/json"}

        _own_client = client is None
        if _own_client:
            client = httpx.AsyncClient(timeout=timeout)

        backoff = backoff_start
        try:
            for attempt in range(1, max_retries + 1):
                try:
                    r = await client.post(
                        self.base_url,
                        params=params,
                        headers=headers,
                        json=payload,
                    )

                    if r.status_code in (429, 500, 502, 503, 504):
                        ra = r.headers.get("Retry-After")
                        wait = self._retry_after_or_backoff(ra, backoff, jitter=True)
                        logger.warning(
                            f"[{call_type}] {r.status_code}; sleeping {wait:.2f}s "
                            f"(attempt {attempt}/{max_retries})"
                        )
                        await asyncio.sleep(wait)
                        backoff = min(backoff * 1.5, backoff_cap)
                        continue

                    r.raise_for_status()
                    result = r.json()
                    content_text = self._extract_text(result)
                    return content_text, {
                        "type": call_type,
                        "model": self.model,
                        "usage": self._extract_usage(result),
                        "raw": result,
                    }

                except (httpx.ConnectTimeout, httpx.ReadTimeout, httpx.TransportError) as e:
                    if attempt < max_retries:
                        wait = backoff + random.uniform(0, 0.5)
                        logger.warning(
                            f"[{call_type}] network error {e}; retrying in {wait:.2f}s "
                            f"(attempt {attempt}/{max_retries})"
                        )
                        await asyncio.sleep(wait)
                        backoff = min(backoff * 1.5, backoff_cap)
                        continue
                    logger.error(f"[{call_type}] network error, giving up after {attempt} attempts: {e}")
                    raise

            raise RuntimeError(f"[{call_type}] exhausted retries without success")

        finally:
            if _own_client:
                await client.aclose()

    # -----------------------
    # Private helpers
    # -----------------------

    def _build_payload(
        self,
        *,
        prompt: Optional[str],
        messages: Optional[List[Dict[str, Any]]],
        response_format: str,
        temperature: float,
        max_output_tokens: int,
        top_p: Optional[float],
        top_k: Optional[int],
        extra_generation_config: Optional[Dict[str, Any]],
        extra_safety_settings: Optional[List[Dict[str, Any]]],
    ) -> Dict[str, Any]:
        """
        Gemini expects:
          {
            "contents": [
              {"role": "user", "parts": [{"text": "..."}, ...]},
              {"role": "model", "parts": [{"text": "..."}, ...]},
              ...
            ],
            "generationConfig": {...},
            "safetySettings": [...]
          }
        """
        if (prompt is None) and (not messages):
            raise ValueError("Provide either `prompt` or `messages`.")

        if messages:
            contents = self._to_gemini_contents(messages)
        else:
            contents = [{"role": "user", "parts": [{"text": str(prompt)}]}]

        gen_cfg: Dict[str, Any] = {
            "temperature": temperature,
            "maxOutputTokens": max_output_tokens,
        }
        if top_p is not None:
            gen_cfg["topP"] = top_p
        if top_k is not None:
            gen_cfg["topK"] = top_k

        # Respect class-level default_mime unless caller overrides via response_format
        mime = None
        if response_format == "json":
            mime = "application/json"
        elif response_format == "text":
            mime = self.default_mime or None

        if mime:
            gen_cfg["responseMimeType"] = mime

        if extra_generation_config:
            gen_cfg.update(extra_generation_config)

        payload: Dict[str, Any] = {
            "contents": contents,
            "generationConfig": gen_cfg,
        }

        if extra_safety_settings:
            payload["safetySettings"] = extra_safety_settings

        return payload

    def _to_gemini_contents(self, messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """
        Convert OpenAI-style messages -> Gemini contents.
        - Maps role "system" to a user preamble (Gemini doesn't use system in the same way; we inject as first user part).
        - Supports string or list parts for content.
        """
        contents: List[Dict[str, Any]] = []
        preamble_parts: List[Dict[str, str]] = []

        for m in messages:
            role = m.get("role", "user")
            content = m.get("content", "")

            # Normalize to list of text parts
            if isinstance(content, list):
                text_parts = []
                for c in content:
                    if isinstance(c, dict) and c.get("type") == "text" and "text" in c:
                        text_parts.append({"text": str(c["text"])})
                    elif isinstance(c, str):
                        text_parts.append({"text": c})
                parts = text_parts or [{"text": ""}]
            else:
                parts = [{"text": str(content)}]

            if role == "system":
                # Accumulate into a preamble we’ll prepend as the first user message.
                preamble_parts.extend(parts)
                continue

            gem_role = "user" if role == "user" else "model" if role == "assistant" else "user"
            contents.append({"role": gem_role, "parts": parts})

        if preamble_parts:
            contents.insert(0, {"role": "user", "parts": preamble_parts})

        return contents

    def _extract_text(self, result: Dict[str, Any]) -> str:
        """
        Defensive parsing of Gemini response:
          {
            "candidates": [
              {
                "content": {
                  "parts": [{"text": "..."}]
                }
              }
            ]
          }
        """
        try:
            candidates = result.get("candidates") or []
            if not candidates:
                raise ValueError("No candidates in response")

            content = candidates[0].get("content") or {}
            parts = content.get("parts") or []
            # Find first text part
            for p in parts:
                if "text" in p and isinstance(p["text"], str):
                    return p["text"]

            # Fallback: sometimes tool calls or other modalities appear
            return json.dumps(parts)  # ensure we return something meaningful
        except Exception as e:
            raise RuntimeError(f"Failed to parse Gemini response: {e}")

    def _extract_usage(self, _result: Dict[str, Any]) -> Dict[str, Any]:
        """
        The public REST may not include detailed token usage consistently.
        Keep this for symmetry with your OpenAI service.
        """
        return {}

    def _retry_after_or_backoff(self, retry_after_header: Optional[str], backoff: float, jitter: bool = False) -> float:
        if retry_after_header:
            try:
                wait = float(retry_after_header) + 1.0
                return wait
            except Exception:
                pass
        return backoff + (random.uniform(0, 0.5) if jitter else 0.0)
