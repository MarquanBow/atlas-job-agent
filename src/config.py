"""Environment validation and settings loader.

Every secret, ID and URL is read from the environment (or a local `.env`).
Each process validates only the features it actually uses, so the daily scan
doesn't need a Discord token and a dry run doesn't need Sheets credentials.
"""

from __future__ import annotations

import json
import logging
import os
import sys
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parent.parent

load_dotenv(ROOT_DIR / ".env")


class ConfigError(RuntimeError):
    """Raised when required configuration is missing or malformed."""


def _str(name: str, default: str | None = None) -> str | None:
    value = os.getenv(name)
    if value is None or value.strip() == "":
        return default
    return value.strip()


def _int(name: str, default: int) -> int:
    raw = _str(name)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from exc


def _float(name: str, default: float) -> float:
    raw = _str(name)
    if raw is None:
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a number, got {raw!r}") from exc


def _bool(name: str, default: bool) -> bool:
    raw = _str(name)
    if raw is None:
        return default
    if raw.lower() in {"1", "true", "yes", "on"}:
        return True
    if raw.lower() in {"0", "false", "no", "off"}:
        return False
    raise ConfigError(f"{name} must be a boolean, got {raw!r}")


def _path(name: str, default: str) -> Path:
    p = Path(_str(name, default))  # type: ignore[arg-type]
    return p if p.is_absolute() else ROOT_DIR / p


def normalize_database_url(url: str) -> str:
    """Force the psycopg3 driver for the postgres:// URLs Railway/Heroku emit."""
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix):]
    return url


# feature -> settings attributes (with their env var names) that must be set
_FEATURE_REQUIREMENTS: dict[str, list[tuple[str, str]]] = {
    "db": [("database_url", "DATABASE_URL")],
    "sheets": [
        ("google_service_account_json", "GOOGLE_SERVICE_ACCOUNT_JSON"),
        ("google_sheet_id", "GOOGLE_SHEET_ID"),
    ],
    "discord": [
        ("discord_bot_token", "DISCORD_BOT_TOKEN"),
        ("discord_channel_id", "DISCORD_CHANNEL_ID"),
    ],
    "adzuna": [("adzuna_app_id", "ADZUNA_APP_ID"), ("adzuna_app_key", "ADZUNA_APP_KEY")],
}


@dataclass(frozen=True)
class Settings:
    database_url: str | None

    llm_provider: str
    gemini_api_key: str | None
    gemini_model: str
    openai_api_key: str | None
    openai_model: str
    llm_request_interval_seconds: float
    llm_timeout_seconds: float
    max_jobs_to_score: int

    fit_score_threshold: int
    skill_coverage_weight: float
    lookback_hours: int
    timezone: str
    daily_run_hour: int

    adzuna_app_id: str | None
    adzuna_app_key: str | None
    adzuna_country: str

    google_service_account_json: str | None
    google_sheet_id: str | None
    google_sheet_tab: str

    discord_bot_token: str | None
    discord_channel_id: int | None
    discord_allowed_user_ids: frozenset[int]
    digest_max_jobs: int

    playwright_headless: bool
    resume_path: Path
    screenshot_dir: Path

    candidate_profile_path: Path
    candidate_profile_json: str | None
    target_companies_path: Path
    http_timeout_seconds: float
    http_max_retries: int
    ingest_max_workers: int
    log_level: str

    @classmethod
    def from_env(cls) -> Settings:
        db_url = _str("DATABASE_URL")
        provider = (_str("LLM_PROVIDER", "gemini") or "gemini").lower()
        if provider not in {"gemini", "openai"}:
            raise ConfigError(f"LLM_PROVIDER must be 'gemini' or 'openai', got {provider!r}")

        channel_raw = _str("DISCORD_CHANNEL_ID")
        try:
            channel_id = int(channel_raw) if channel_raw else None
        except ValueError as exc:
            raise ConfigError("DISCORD_CHANNEL_ID must be a numeric channel ID") from exc
        try:
            allowed_users = frozenset(
                int(u) for u in (_str("DISCORD_ALLOWED_USER_IDS", "") or "").replace(" ", "").split(",") if u
            )
        except ValueError as exc:
            raise ConfigError("DISCORD_ALLOWED_USER_IDS must be comma-separated numeric user IDs") from exc

        threshold = _int("FIT_SCORE_THRESHOLD", 70)
        if not 0 <= threshold <= 100:
            raise ConfigError("FIT_SCORE_THRESHOLD must be between 0 and 100")
        tz_name = _str("TIMEZONE", "America/New_York") or "America/New_York"
        try:
            ZoneInfo(tz_name)
        except ZoneInfoNotFoundError as exc:
            raise ConfigError(f"TIMEZONE {tz_name!r} is not a valid IANA zone (e.g. America/New_York)") from exc
        run_hour = _int("DAILY_RUN_HOUR", 12)
        if not 0 <= run_hour <= 23:
            raise ConfigError("DAILY_RUN_HOUR must be 0-23")
        coverage_weight = _float("SKILL_COVERAGE_WEIGHT", 0.4)
        if not 0 <= coverage_weight <= 1:
            raise ConfigError("SKILL_COVERAGE_WEIGHT must be between 0 and 1")

        return cls(
            database_url=normalize_database_url(db_url) if db_url else None,
            llm_provider=provider,
            gemini_api_key=_str("GEMINI_API_KEY"),
            gemini_model=_str("GEMINI_MODEL", "gemini-3.5-flash-lite"),  # type: ignore[arg-type]
            openai_api_key=_str("OPENAI_API_KEY"),
            openai_model=_str("OPENAI_MODEL", "gpt-4o-mini"),  # type: ignore[arg-type]
            llm_request_interval_seconds=_float("LLM_REQUEST_INTERVAL_SECONDS", 4.5),
            llm_timeout_seconds=_float("LLM_TIMEOUT_SECONDS", 60.0),
            max_jobs_to_score=_int("MAX_JOBS_TO_SCORE", 150),
            fit_score_threshold=threshold,
            skill_coverage_weight=coverage_weight,
            lookback_hours=_int("LOOKBACK_HOURS", 24),
            timezone=tz_name,
            daily_run_hour=run_hour,
            adzuna_app_id=_str("ADZUNA_APP_ID"),
            adzuna_app_key=_str("ADZUNA_APP_KEY"),
            adzuna_country=_str("ADZUNA_COUNTRY", "us"),  # type: ignore[arg-type]
            google_service_account_json=_str("GOOGLE_SERVICE_ACCOUNT_JSON"),
            google_sheet_id=_str("GOOGLE_SHEET_ID"),
            google_sheet_tab=_str("GOOGLE_SHEET_TAB", "Jobs"),  # type: ignore[arg-type]
            discord_bot_token=_str("DISCORD_BOT_TOKEN"),
            discord_channel_id=channel_id,
            discord_allowed_user_ids=allowed_users,
            digest_max_jobs=_int("DIGEST_MAX_JOBS", 20),
            playwright_headless=_bool("PLAYWRIGHT_HEADLESS", True),
            resume_path=_path("RESUME_PATH", "data/resumes/resume.pdf"),
            screenshot_dir=_path("SCREENSHOT_DIR", "data/screenshots"),
            candidate_profile_path=_path("CANDIDATE_PROFILE_PATH", "config/candidate_profile.json"),
            candidate_profile_json=_str("CANDIDATE_PROFILE_JSON"),
            target_companies_path=_path("TARGET_COMPANIES_PATH", "config/target_companies.json"),
            http_timeout_seconds=_float("HTTP_TIMEOUT_SECONDS", 20.0),
            http_max_retries=_int("HTTP_MAX_RETRIES", 3),
            ingest_max_workers=_int("INGEST_MAX_WORKERS", 8),
            log_level=(_str("LOG_LEVEL", "INFO") or "INFO").upper(),
        )

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    @property
    def adzuna_enabled(self) -> bool:
        return bool(self.adzuna_app_id and self.adzuna_app_key)

    @property
    def llm_api_key(self) -> str | None:
        return self.gemini_api_key if self.llm_provider == "gemini" else self.openai_api_key

    def validate(self, *features: str) -> None:
        """Raise ConfigError listing every missing variable for the given features.

        Features: "db", "llm", "sheets", "discord", "adzuna".
        """
        missing: list[str] = []
        for feature in features:
            if feature == "llm":
                if not self.llm_api_key:
                    missing.append("GEMINI_API_KEY" if self.llm_provider == "gemini" else "OPENAI_API_KEY")
                continue
            if feature not in _FEATURE_REQUIREMENTS:
                raise ValueError(f"Unknown feature {feature!r}")
            missing += [env for attr, env in _FEATURE_REQUIREMENTS[feature] if not getattr(self, attr)]
        if missing:
            raise ConfigError(
                "Missing required environment variables: "
                + ", ".join(dict.fromkeys(missing))
                + ". See .env.example."
            )

    def redacted(self) -> dict[str, Any]:
        """Settings safe to log (secrets masked)."""
        secret_markers = ("key", "token", "json", "database_url")
        out: dict[str, Any] = {}
        for f in fields(self):
            value = getattr(self, f.name)
            if value and any(m in f.name for m in secret_markers):
                value = "***"
            out[f.name] = str(value) if isinstance(value, Path) else value
        return out


def _load_json(path: Path, label: str) -> dict[str, Any]:
    if not path.exists():
        raise ConfigError(f"{label} not found at {path}")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{label} at {path} is not valid JSON: {exc}") from exc


def load_candidate_profile(settings: Settings) -> dict[str, Any]:
    """Load the profile from CANDIDATE_PROFILE_JSON (deploys) or the gitignored local file."""
    if settings.candidate_profile_json:
        try:
            profile = json.loads(settings.candidate_profile_json)
        except json.JSONDecodeError as exc:
            raise ConfigError(f"CANDIDATE_PROFILE_JSON is not valid JSON: {exc}") from exc
    elif settings.candidate_profile_path.exists():
        profile = _load_json(settings.candidate_profile_path, "Candidate profile")
    else:
        example = settings.candidate_profile_path.with_name("candidate_profile.example.json")
        raise ConfigError(
            f"Candidate profile not found at {settings.candidate_profile_path}. "
            f"Copy {example.name} to {settings.candidate_profile_path.name} and fill it in, "
            "or set CANDIDATE_PROFILE_JSON."
        )
    for key in ("name", "core_skills", "target_roles", "dealbreakers"):
        if key not in profile:
            raise ConfigError(f"Candidate profile is missing required key {key!r}")
    # Stray spaces from hand-editing would otherwise be typed into application forms.
    profile["contact"] = {
        k: v.strip() if isinstance(v, str) else v for k, v in (profile.get("contact") or {}).items()
    }
    return profile


def load_target_companies(settings: Settings) -> dict[str, Any]:
    return _load_json(settings.target_companies_path, "Target companies config")


def configure_logging(level: str = "INFO") -> None:
    # Job data is full of non-ASCII; don't let a cp1252 Windows console crash a print.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s | %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S%z",
        stream=sys.stdout,
        force=True,
    )
    # Third-party clients are chatty at INFO.
    for noisy in ("httpx", "httpx2", "httpcore", "google_genai", "urllib3", "openai", "discord.gateway"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
