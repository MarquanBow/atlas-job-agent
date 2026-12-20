"""Notifier layer.

Everything upstream (ingestion, scoring, autofill) talks to the `Notifier`
interface using plain `JobDigestItem` DTOs, never to Discord directly. Adding
Twilio SMS later means writing one new `Notifier` subclass and registering it
in `get_notifier()` — nothing else changes.
"""

from __future__ import annotations

import logging
import uuid
from abc import ABC, abstractmethod
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime

from src.config import Settings

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class JobDigestItem:
    job_id: uuid.UUID
    company: str
    title: str
    url: str
    source: str
    posted_at: datetime
    score: int | None = None
    location: str | None = None
    workplace_type: str | None = None
    summary: str | None = None
    matched_skills: list[str] = field(default_factory=list)
    missing_skills: list[str] = field(default_factory=list)
    llm_score: int | None = None
    skills_matched_count: int | None = None
    skills_required_count: int | None = None
    skill_coverage: float | None = None

    @property
    def skill_match(self) -> str | None:
        """e.g. '4/5 required skills · 75% overall', or None if no skills were extracted."""
        parts = []
        if self.skills_required_count:
            parts.append(f"{self.skills_matched_count}/{self.skills_required_count} required skills")
        if self.skill_coverage is not None:
            parts.append(f"{self.skill_coverage:.0%} overall")
        return " · ".join(parts) or None

    @classmethod
    def from_job(cls, job) -> JobDigestItem:  # job: src.db.Job (untyped to keep this layer decoupled)
        details = job.fit_details or {}
        return cls(
            job_id=job.id,
            company=job.company,
            title=job.title,
            url=job.url,
            source=job.source,
            posted_at=job.posted_at,
            score=job.fit_score,
            location=job.location,
            workplace_type=job.workplace_type,
            summary=job.fit_summary,
            matched_skills=list(details.get("matched_skills") or []),
            missing_skills=list(details.get("missing_skills") or []),
            llm_score=details.get("llm_score"),
            skills_matched_count=details.get("skills_matched_count"),
            skills_required_count=details.get("skills_required_count"),
            skill_coverage=details.get("skill_coverage"),
        )


class Notifier(ABC):
    # Only live channels (Discord, SMS, ...) move jobs to SENT.
    is_live: bool = True

    @abstractmethod
    def send_digest(
        self, items: Sequence[JobDigestItem], *, since: datetime | None = None
    ) -> dict[uuid.UUID, int | None]:
        """Deliver the daily digest (also when `items` is empty, so a quiet day is visible).

        `since` is the start of the scan window. Returns {job_id: message_id or None}
        for every item successfully delivered; the caller marks exactly those as SENT.
        """


class ConsoleNotifier(Notifier):
    """Prints the digest to stdout. Used for dry runs and as a no-config fallback."""

    is_live = False

    def send_digest(
        self, items: Sequence[JobDigestItem], *, since: datetime | None = None
    ) -> dict[uuid.UUID, int | None]:
        if not items:
            print("\n(no matches today)\n")
            return {}
        print(f"\n{'=' * 78}\n A.T.L.A.S. digest — {len(items)} match(es)\n{'=' * 78}")
        for i, it in enumerate(items, 1):
            where = " · ".join(filter(None, [it.location, it.workplace_type]))
            print(f"\n{i:>2}. [{it.score if it.score is not None else '--':>3}] {it.title} @ {it.company}")
            if where:
                print(f"     {where}")
            print(f"     posted {it.posted_at:%Y-%m-%d %H:%M} UTC via {it.source}")
            if it.skill_match:
                print(f"     {it.skill_match} · LLM fit {it.llm_score}")
            if it.summary:
                print(f"     {it.summary}")
            if it.matched_skills:
                print(f"     + {', '.join(it.matched_skills)}")
            if it.missing_skills:
                print(f"     - {', '.join(it.missing_skills)}")
            print(f"     {it.url}")
            print(f"     id={it.job_id}")
        print()
        return {it.job_id: None for it in items}


def get_notifier(settings: Settings, *, dry_run: bool = False) -> Notifier:
    if dry_run:
        return ConsoleNotifier()
    if settings.discord_bot_token and settings.discord_channel_id:
        from .discord_notifier import DiscordNotifier

        return DiscordNotifier(settings, max_jobs=settings.digest_max_jobs)
    log.warning("DISCORD_BOT_TOKEN / DISCORD_CHANNEL_ID not set; printing the digest to the console")
    return ConsoleNotifier()
