"""LLM fit-scoring with structured JSON output (Gemini or OpenAI).

Pipeline per job:
  1. Cheap deterministic prefilters (title / location / hard dealbreaker keywords).
  2. LLM call constrained to the `FitResult` schema.
  3. Caller applies threshold + dealbreaker rule (see `db.record_score`).
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator
from tenacity import before_sleep_log, retry, stop_after_attempt, wait_exponential_jitter

from src.config import Settings

log = logging.getLogger(__name__)

MAX_DESCRIPTION_CHARS = 12_000


class FitResult(BaseModel):
    score: int = Field(description="Overall fit 0-100 per the rubric.")
    dealbreakers_triggered: list[str] = Field(
        description="Exact names from the candidate's dealbreaker list that the posting EXPLICITLY triggers. Empty if none."
    )
    matched_skills: list[str] = Field(description="Candidate core skills the posting asks for.")
    missing_skills: list[str] = Field(description="Important required skills the candidate lacks.")
    seniority_fit: Literal["under", "match", "over"] = Field(
        description="'under' if the role needs much more experience, 'over' if it's far too junior."
    )
    work_arrangement_ok: bool = Field(
        description="True if remote, or hybrid/on-site in the Charlotte, NC area."
    )
    summary: str = Field(description="Two sentences max: why this is or isn't a fit.")

    @field_validator("score", mode="before")
    @classmethod
    def _clamp(cls, v: Any) -> int:
        return max(0, min(100, int(round(float(v)))))


SYSTEM_PROMPT = """\
You are a precise technical recruiter scoring how well a job posting fits ONE candidate.
Return only the JSON object requested. Be strict and evidence-based; never invent requirements.

Scoring rubric (0-100):
- 90-100: Target role, strong stack overlap, seniority matches, work arrangement OK.
- 70-89: Solid fit with minor gaps (one secondary skill missing, slightly senior).
- 50-69: Partial fit (adjacent role, significant stack mismatch, or notable seniority gap).
- 0-49: Poor fit (different discipline, wrong stack, far too senior/junior, location impossible).

Rules:
- Work arrangement: fully remote within the US is OK. Hybrid or on-site is OK ONLY in/near Charlotte, NC.
  Hybrid/on-site elsewhere with no remote option => work_arrangement_ok=false and score <= 40.
- Seniority: the candidate has the stated years of experience. Roles demanding 7+ years, Staff,
  or Principal level => seniority_fit="under" and cap the score at 60.
- Dealbreakers: list one ONLY when the posting text explicitly supports it. Examples:
  "Security Clearance Required" => requires an active/obtainable clearance (Secret, TS/SCI, polygraph).
  "Unpaid" => volunteer/unpaid/equity-only roles.
  "Relocation Only Outside NC" => on-site/hybrid that requires relocating to a location outside NC with no remote option.
  Do NOT flag a dealbreaker on mere absence of information.
- If the description is a short snippet (aggregator source), judge from what is available and say so in the summary.
"""


def _build_user_prompt(profile: dict[str, Any], job: dict[str, Any]) -> str:
    candidate = {
        k: profile.get(k)
        for k in ("name", "location", "work_preferences", "target_roles", "core_skills",
                  "experience_years", "education", "dealbreakers")
    }
    description = (job.get("description") or "")[:MAX_DESCRIPTION_CHARS]
    return (
        "CANDIDATE PROFILE:\n"
        f"{json.dumps(candidate, indent=2)}\n\n"
        "JOB POSTING:\n"
        f"Company: {job.get('company')}\n"
        f"Title: {job.get('title')}\n"
        f"Location: {job.get('location') or 'Not specified'}\n"
        f"Workplace type: {job.get('workplace_type') or 'Not specified'}\n"
        f"Source: {job.get('source')}\n"
        f"Description:\n{description or '(no description provided)'}\n"
    )


def _compile_words(words: list[str]) -> re.Pattern[str] | None:
    words = [w.strip() for w in words if w and w.strip()]
    if not words:
        return None
    alts = "|".join(re.escape(w) for w in sorted(words, key=len, reverse=True))
    return re.compile(rf"(?<![a-z0-9])(?:{alts})(?![a-z0-9])", re.IGNORECASE)


# High-precision patterns only; anything subtler goes to the LLM.
_HARD_DEALBREAKERS: list[tuple[str, re.Pattern[str]]] = [
    (
        "Security Clearance Required",
        re.compile(
            r"\b(ts/sci|top secret|polygraph)\b"
            r"|\b(active|current)\s+(secret|top secret|ts/sci|dod|government|security)\s+(security\s+)?clearance\b"
            r"|\bclearance\s+(is\s+)?required\b"
            r"|\bmust\s+(be\s+able\s+to\s+)?(obtain|hold|possess|maintain)\s+(an?\s+)?(active\s+)?"
            r"(secret|top secret|security|government|dod)\s+clearance\b",
            re.IGNORECASE,
        ),
    ),
    ("Unpaid", re.compile(r"\bunpaid\b|\bthis is a volunteer (role|position)\b", re.IGNORECASE)),
]


class LLMMatcher:
    def __init__(self, settings: Settings, profile: dict[str, Any], prefilters: dict[str, Any] | None = None):
        self.settings = settings
        self.profile = profile
        prefilters = prefilters or {}
        self._title_include = _compile_words(prefilters.get("title_include_any", []))
        self._title_exclude = _compile_words(prefilters.get("title_exclude_any", []))
        self._location_allow = _compile_words(prefilters.get("location_allow_any", []))
        self._location_block = _compile_words(prefilters.get("location_block_any", []))
        self._remote = _compile_words(["remote"])
        self._lock = threading.Lock()
        self._last_call = 0.0
        self._client: Any = None

    # ------------------------------------------------------------------ prefilter

    def prefilter(self, job: dict[str, Any]) -> str | None:
        """Return a rejection reason, or None if the job should go to the LLM."""
        title = job.get("title") or ""
        if self._title_include and not self._title_include.search(title):
            return "Prefilter: title not an engineering role"
        if self._title_exclude and (m := self._title_exclude.search(title)):
            return f"Prefilter: title excluded ({m.group(0)!r})"

        if reason := self._location_reason(job):
            return reason

        text = f"{title}\n{job.get('description') or ''}"
        for name, pattern in _HARD_DEALBREAKERS:
            if m := pattern.search(text):
                return f"Dealbreaker: {name} (matched {m.group(0)!r})"
        return None

    def _location_reason(self, job: dict[str, Any]) -> str | None:
        """US/Charlotte term -> keep; foreign term -> drop; otherwise keep only if remote."""
        if not self._location_allow:
            return None
        location = " ".join(filter(None, [job.get("location"), job.get("workplace_type")]))
        if not location or self._location_allow.search(location):
            return None
        if self._location_block and (m := self._location_block.search(location)):
            return f"Prefilter: non-US location ({m.group(0)!r} in {job.get('location')!r})"
        if self._remote.search(location):
            return None
        return f"Prefilter: on-site/hybrid outside target area ({job.get('location')!r})"

    # ------------------------------------------------------------------ LLM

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

                self._client = genai.Client(api_key=self.settings.gemini_api_key)
            else:
                from openai import OpenAI

                self._client = OpenAI(api_key=self.settings.openai_api_key, max_retries=0)
        return self._client

    def _call_gemini(self, prompt: str) -> FitResult:
        from google.genai import types

        resp = self._get_client().models.generate_content(
            model=self.settings.gemini_model,
            contents=prompt,
            config=types.GenerateContentConfig(
                system_instruction=SYSTEM_PROMPT,
                response_mime_type="application/json",
                response_schema=FitResult,
                temperature=0.2,
            ),
        )
        if isinstance(resp.parsed, FitResult):
            return resp.parsed
        if not resp.text:
            raise ValueError(f"Empty Gemini response (finish reason: {resp.candidates and resp.candidates[0].finish_reason})")
        return FitResult.model_validate_json(resp.text)

    def _call_openai(self, prompt: str) -> FitResult:
        completion = self._get_client().chat.completions.parse(
            model=self.settings.openai_model,
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": prompt},
            ],
            response_format=FitResult,
            temperature=0.2,
        )
        message = completion.choices[0].message
        if message.parsed is None:
            raise ValueError(f"OpenAI returned no parsed output (refusal: {message.refusal!r})")
        return message.parsed

    def score(self, job: dict[str, Any]) -> FitResult:
        """Score one job (dict with company/title/location/description...). Retries transient errors."""
        prompt = _build_user_prompt(self.profile, job)
        call = self._call_gemini if self.settings.llm_provider == "gemini" else self._call_openai

        @retry(
            reraise=True,
            stop=stop_after_attempt(4),
            wait=wait_exponential_jitter(initial=2, max=60),
            before_sleep=before_sleep_log(log, logging.WARNING),
        )
        def _attempt() -> FitResult:
            self._throttle()
            return call(prompt)

        return _attempt()
