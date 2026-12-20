"""LLM fit-scoring with structured JSON output (Gemini or OpenAI).

Pipeline per job:
  1. Cheap deterministic prefilters (title / location / hard dealbreaker keywords).
  2. LLM call constrained to the `LLMAssessment` schema: a holistic score plus a
     per-skill breakdown of what the listing asks for.
  3. `combine_scores` blends the holistic score with skill coverage (share of
     required skills the candidate has) into the final `FitResult.score`.
  4. Caller applies threshold + dealbreaker rule (see `db.record_score`).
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


def _clamp_score(v: Any) -> int:
    return max(0, min(100, int(round(float(v)))))


class SkillRequirement(BaseModel):
    skill: str = Field(
        description="One skill/language/tool the listing asks for. Merge either-or options into one entry, e.g. 'Go / Rust / Ruby'."
    )
    required: bool = Field(description="True if required/must-have; false if preferred/nice-to-have/bonus.")
    candidate_has: bool = Field(
        description="True only if the candidate's core skills include it or a direct equivalent (for either-or entries: any one option)."
    )


class LLMAssessment(BaseModel):
    """Exactly what the LLM returns (used as the structured-output schema)."""

    score: int = Field(description="Holistic fit 0-100 per the rubric.")
    dealbreakers_triggered: list[str] = Field(
        description="Exact names from the candidate's dealbreaker list that the posting EXPLICITLY triggers. Empty if none."
    )
    skill_requirements: list[SkillRequirement] = Field(
        description="Every distinct technical skill, language, framework or tool the listing asks for (max 15)."
    )
    min_years_required: int | None = Field(
        description="Minimum years of professional experience the listing REQUIRES (lower bound of a range; "
        "'5+ years' => 5). Null if not stated or only listed as preferred."
    )
    work_arrangement_ok: bool = Field(
        description="True if remote, or hybrid/on-site in the Charlotte, NC area."
    )
    summary: str = Field(description="Two sentences max: why this is or isn't a fit.")

    @field_validator("score", mode="before")
    @classmethod
    def _clamp(cls, v: Any) -> int:
        return _clamp_score(v)


class FitResult(BaseModel):
    """Final result: the LLM assessment plus the blended score computed in code."""

    score: int  # final blended score; this is what the threshold applies to
    llm_score: int  # the LLM's holistic score
    skill_coverage: float | None  # weighted share of listed skills the candidate has (0-1); None if too few listed
    skills_matched_count: int  # required skills the candidate has
    skills_required_count: int  # required skills listed
    dealbreakers_triggered: list[str]
    matched_skills: list[str]
    missing_skills: list[str]
    skill_requirements: list[SkillRequirement]
    min_years_required: int | None
    seniority_fit: Literal["under", "match", "unstated"]  # from years only, never from the title
    work_arrangement_ok: bool
    summary: str

    @field_validator("score", "llm_score", mode="before")
    @classmethod
    def _clamp(cls, v: Any) -> int:
        return _clamp_score(v)


PREFERRED_SKILL_WEIGHT = 0.5  # a nice-to-have counts half as much as a requirement
MIN_SKILLS_FOR_COVERAGE = 3  # below this, one skill swings coverage 0<->100%; trust the LLM alone
OVER_EXPERIENCE_CAP = 60  # max score when the listing requires more years than the candidate has


def combine_scores(
    assessment: LLMAssessment, coverage_weight: float, candidate_years: float | None = None
) -> FitResult:
    """Blend the LLM's holistic score with skill coverage, then apply the years rule.

    coverage = weighted share of listed skills the candidate has, where required skills
    count 1 and nice-to-haves count PREFERRED_SKILL_WEIGHT. final = (1-w)*llm + w*coverage*100.
    Listings naming fewer than MIN_SKILLS_FOR_COVERAGE skills use the LLM score alone.

    Seniority comes only from the listing's minimum required years, never its title
    ("Senior", "III", "Lead"): requiring more than `candidate_years` caps the score at
    OVER_EXPERIENCE_CAP; requiring that many or fewer (or not saying) carries no penalty.
    Coverage can't lift a job past a location problem: the final score then never
    exceeds the LLM's own score.
    """
    reqs = assessment.skill_requirements
    required = [r for r in reqs if r.required]
    matched_count = sum(r.candidate_has for r in required)

    coverage: float | None = None
    if len(reqs) >= MIN_SKILLS_FOR_COVERAGE:
        weights = [1.0 if r.required else PREFERRED_SKILL_WEIGHT for r in reqs]
        coverage = sum(w for w, r in zip(weights, reqs) if r.candidate_has) / sum(weights)

    if coverage is None:
        final = float(assessment.score)
    else:
        final = (1 - coverage_weight) * assessment.score + coverage_weight * coverage * 100
    if not assessment.work_arrangement_ok:
        final = min(final, assessment.score)

    min_years = assessment.min_years_required
    if min_years is None or candidate_years is None:
        seniority: Literal["under", "match", "unstated"] = "unstated"
    elif min_years > candidate_years:
        seniority = "under"
        final = min(final, OVER_EXPERIENCE_CAP)
    else:
        seniority = "match"

    # Required gaps first, then nice-to-haves.
    missing = [r.skill for r in sorted(reqs, key=lambda r: not r.required) if not r.candidate_has]
    return FitResult(
        score=final,
        llm_score=assessment.score,
        skill_coverage=round(coverage, 3) if coverage is not None else None,
        skills_matched_count=matched_count,
        skills_required_count=len(required),
        dealbreakers_triggered=assessment.dealbreakers_triggered,
        matched_skills=[r.skill for r in reqs if r.candidate_has],
        missing_skills=missing,
        skill_requirements=reqs,
        min_years_required=min_years,
        seniority_fit=seniority,
        work_arrangement_ok=assessment.work_arrangement_ok,
        summary=assessment.summary,
    )


SYSTEM_PROMPT = """\
You are a precise technical recruiter scoring how well a job posting fits ONE candidate.
Return only the JSON object requested. Be strict and evidence-based; never invent requirements.

Scoring rubric (0-100):
- 90-100: Target role, strong stack overlap, work arrangement OK.
- 70-89: Solid fit with minor gaps (one secondary skill missing).
- 50-69: Partial fit (adjacent role or significant stack mismatch).
- 0-49: Poor fit (different discipline, wrong stack, location impossible).

Rules:
- Work arrangement: fully remote within the US is OK. Hybrid or on-site is OK ONLY in/near Charlotte, NC.
  Hybrid/on-site elsewhere with no remote option => work_arrangement_ok=false and score <= 40.
- Seniority: do NOT factor seniority or years of experience into the score, and ignore title words
  like "Senior", "Lead", "II", "III". Just extract min_years_required: the minimum years of professional
  experience the listing requires (lower bound of a range: "3-7 years" => 3; "5+ years" => 5). If several
  are given, use the overall software/engineering experience requirement. Use null if no years are
  stated or they appear only under preferred/nice-to-have. The system applies the years rule itself.
- Dealbreakers: list one ONLY when the posting text explicitly supports it. Examples:
  "Security Clearance Required" => requires an active/obtainable clearance (Secret, TS/SCI, polygraph).
  "Unpaid" => volunteer/unpaid/equity-only roles.
  "Relocation Only Outside NC" => on-site/hybrid that requires relocating to a location outside NC with no remote option.
  Do NOT flag a dealbreaker on mere absence of information.
- Skill requirements: list every distinct technical skill the listing asks for (languages, frameworks,
  databases, cloud/tools), up to 15. Merge either-or options ("Go, Rust, or Ruby") into ONE entry.
  Mark required=true for must-haves and required=false for "preferred", "nice to have", "bonus", "plus".
  candidate_has=true only if the candidate's core skills include it or a direct equivalent
  (e.g. PostgreSQL satisfies "SQL" or "relational databases"; React satisfies "modern JavaScript frameworks").
  Do not count soft skills or domain knowledge as skills.
- If the description is a short snippet (aggregator source), judge from what is available and say so in the summary.
"""


def _build_user_prompt(profile: dict[str, Any], job: dict[str, Any]) -> str:
    candidate = {
        k: profile.get(k)
        for k in ("name", "location", "work_preferences", "target_roles", "core_skills",
                  "education", "dealbreakers")  # experience_years is applied in code, not by the LLM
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

    def _call_gemini(self, prompt: str) -> LLMAssessment:
        from google.genai import types

        resp = self._get_client().models.generate_content(
            model=self.settings.gemini_model,
            contents=prompt,
            config=types.GenerateContentConfig(
                system_instruction=SYSTEM_PROMPT,
                response_mime_type="application/json",
                response_schema=LLMAssessment,
                temperature=0.2,
            ),
        )
        if isinstance(resp.parsed, LLMAssessment):
            return resp.parsed
        if not resp.text:
            raise ValueError(f"Empty Gemini response (finish reason: {resp.candidates and resp.candidates[0].finish_reason})")
        return LLMAssessment.model_validate_json(resp.text)

    def _call_openai(self, prompt: str) -> LLMAssessment:
        completion = self._get_client().chat.completions.parse(
            model=self.settings.openai_model,
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": prompt},
            ],
            response_format=LLMAssessment,
            temperature=0.2,
        )
        message = completion.choices[0].message
        if message.parsed is None:
            raise ValueError(f"OpenAI returned no parsed output (refusal: {message.refusal!r})")
        return message.parsed

    def score(self, job: dict[str, Any]) -> FitResult:
        """Score one job (dict with company/title/location/description...). Retries transient errors.

        Returns the LLM assessment blended with skill coverage (see `combine_scores`).
        """
        prompt = _build_user_prompt(self.profile, job)
        call = self._call_gemini if self.settings.llm_provider == "gemini" else self._call_openai

        @retry(
            reraise=True,
            stop=stop_after_attempt(4),
            wait=wait_exponential_jitter(initial=2, max=60),
            before_sleep=before_sleep_log(log, logging.WARNING),
        )
        def _attempt() -> LLMAssessment:
            self._throttle()
            return call(prompt)

        return combine_scores(
            _attempt(), self.settings.skill_coverage_weight, self.profile.get("experience_years")
        )
