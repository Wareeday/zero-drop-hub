"""Tiny OpenAI-compatible chat client. Works with Groq (free tier) or a local Ollama server."""
from __future__ import annotations

import json
import re
import time

import httpx


class LLM:
    def __init__(self, settings, http: httpx.Client):
        self.s = settings
        self.http = http

    @property
    def enabled(self) -> bool:
        return bool(self.s.llm_api_key)

    def chat(self, messages, model, *, json_mode=False, max_tokens=600, temperature=0.0) -> str:
        payload = {"model": model, "messages": messages, "temperature": temperature, "max_tokens": max_tokens}
        if json_mode:
            payload["response_format"] = {"type": "json_object"}
        url = f"{self.s.llm_base_url.rstrip('/')}/chat/completions"
        headers = {"Authorization": f"Bearer {self.s.llm_api_key}"}
        for attempt in (1, 2):
            r = self.http.post(url, headers=headers, json=payload, timeout=40)
            if r.status_code in (429, 500, 502, 503) and attempt == 1:
                time.sleep(min(float(r.headers.get("retry-after", "2") or 2), 3))
                continue
            r.raise_for_status()
            return r.json()["choices"][0]["message"]["content"] or ""
        raise RuntimeError("unreachable")

    def chat_json(self, messages, model, *, json_mode=True, max_tokens=600) -> dict:
        text = self.chat(messages, model, json_mode=json_mode, max_tokens=max_tokens)
        m = re.search(r"\{.*\}", text, re.S)
        if not m:
            raise ValueError("model returned no JSON object")
        return json.loads(m.group(0))
