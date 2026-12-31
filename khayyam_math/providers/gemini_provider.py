"""Gemini back-end (free tier).

Uses Google's OpenAI-compatible endpoint, so it needs only the ``openai`` SDK that the base install already has.
Default model is ``gemini-3.5-flash-lite``; override with ``model=`` or ``KHAYYAM_MODEL``.  Key: ``GEMINI_API_KEY``.
The free tier has rate limits (requests per minute and per day) and Google may use free-tier prompts to improve its
products: do not send private student data through it.  A call that keeps hitting the limit raises ``RateLimited``.
"""
from __future__ import annotations

import time
from typing import Optional

BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"


class RateLimited(RuntimeError):
    pass


class GeminiProvider:
    def __init__(self, model: str, api_key: Optional[str] = None, base_url: Optional[str] = None, retries: int = 3) -> None:
        if not api_key:
            raise ValueError("GEMINI_API_KEY is not set.  Pass api_key=... to KhayyamMath(...) or export GEMINI_API_KEY.")
        try:
            from openai import OpenAI
        except ImportError as exc:
            raise ImportError("The Gemini provider needs the 'openai' package.  Install with: pip install khayyam-math") from exc
        self.model = model
        self.retries = retries
        self._client = OpenAI(api_key=api_key, base_url=base_url or BASE_URL)

    def complete(self, system: str, user: str, max_tokens: int = 2048, temperature: float = 0.0) -> str:
        last = None
        for attempt in range(self.retries):
            try:
                resp = self._client.chat.completions.create(
                    model=self.model,
                    messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
                    temperature=temperature, max_tokens=max_tokens, response_format={"type": "json_object"},
                )
                return (resp.choices[0].message.content or "").strip()
            except Exception as exc:  # the SDK raises RateLimitError for HTTP 429
                last = exc
                if "429" in str(exc) or exc.__class__.__name__ == "RateLimitError":
                    time.sleep(2 ** attempt * 5)
                    continue
                raise
        raise RateLimited(f"Gemini free tier is rate limited: {last}")
