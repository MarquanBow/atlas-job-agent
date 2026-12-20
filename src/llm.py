"""Shared structured-output LLM client (Gemini or OpenAI) with throttling, timeouts and retries."""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, TypeVar

from pydantic import BaseModel
from tenacity import before_sleep_log, retry, stop_after_attempt, wait_exponential_jitter

from src.config import Settings

log = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)


class StructuredLLM:
    def __init__(self, settings: Settings):
        self.settings = settings
        self._lock = threading.Lock()
        self._last_call = 0.0
        self._client: Any = None

    def _throttle(self) -> None:
        with self._lock:
            wait = self.settings.llm_request_interval_seconds - (time.monotonic() - self._last_call)
            if wait > 0:
                time.sleep(wait)
            self._last_call = time.monotonic()

    def _get_client(self) -> Any:
        if self._client is None:
            if self.settings.llm_provider == "gemini":
                from google import genai
                from google.genai import types

                self._client = genai.Client(
                    api_key=self.settings.gemini_api_key,
                    http_options=types.HttpOptions(timeout=int(self.settings.llm_timeout_seconds * 1000)),
                )
            else:
                from openai import OpenAI

                self._client = OpenAI(
                    api_key=self.settings.openai_api_key,
                    max_retries=0,
                    timeout=self.settings.llm_timeout_seconds,
                )
        return self._client

    def _call_gemini(self, system: str, prompt: str, schema: type[T]) -> T:
        from google.genai import types

        resp = self._get_client().models.generate_content(
            model=self.settings.gemini_model,
            contents=prompt,
            config=types.GenerateContentConfig(
                system_instruction=system,
                response_mime_type="application/json",
                response_schema=schema,
                temperature=0.2,
            ),
        )
        if isinstance(resp.parsed, schema):
            return resp.parsed
        if not resp.text:
            raise ValueError(f"Empty Gemini response (finish reason: {resp.candidates and resp.candidates[0].finish_reason})")
        return schema.model_validate_json(resp.text)

    def _call_openai(self, system: str, prompt: str, schema: type[T]) -> T:
        completion = self._get_client().chat.completions.parse(
            model=self.settings.openai_model,
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": prompt},
            ],
            response_format=schema,
            temperature=0.2,
        )
        message = completion.choices[0].message
        if message.parsed is None:
            raise ValueError(f"OpenAI returned no parsed output (refusal: {message.refusal!r})")
        return message.parsed

    def generate(self, system: str, prompt: str, schema: type[T]) -> T:
        """One structured call, throttled and retried on failure."""
        call = self._call_gemini if self.settings.llm_provider == "gemini" else self._call_openai

        @retry(
            reraise=True,
            stop=stop_after_attempt(4),
            wait=wait_exponential_jitter(initial=2, max=60),
            before_sleep=before_sleep_log(log, logging.WARNING),
        )
        def _attempt() -> T:
            self._throttle()
            return call(system, prompt, schema)

        return _attempt()
