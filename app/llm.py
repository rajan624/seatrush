"""Gemini REST in JSON mode. Primary model, then fallback model on 429/5xx. Returns None on failure."""
import json
import time

import httpx

from app.config import get_settings

URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"


def gemini_json(prompt: str, temperature: float = 0.3, transport=None) -> tuple[dict | None, int]:
    s = get_settings()
    if not s.gemini_api_key:
        return None, 0
    t0 = time.perf_counter()
    body = {"contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": temperature, "responseMimeType": "application/json"}}
    for model in dict.fromkeys([s.gemini_model, s.gemini_fallback_model]):
        try:
            with httpx.Client(timeout=s.llm_timeout_seconds, transport=transport) as c:
                r = c.post(URL.format(model=model), json=body, headers={"x-goog-api-key": s.gemini_api_key})
            if r.status_code == 429 or r.status_code >= 500:
                continue
            r.raise_for_status()
            text = r.json()["candidates"][0]["content"]["parts"][0]["text"]
            return json.loads(text), int((time.perf_counter() - t0) * 1000)
        except (httpx.HTTPError, KeyError, IndexError, ValueError):
            continue
    return None, int((time.perf_counter() - t0) * 1000)
