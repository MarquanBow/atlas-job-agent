"""SQLAlchemy models, engine setup and CRUD helpers.

Deduplication is enforced at two levels:
  1. Hard: a unique constraint on (source, company_key, external_id).
  2. Soft: a content fingerprint (company + title + location) so the same role
     seen via Greenhouse *and* Adzuna is only stored once within 30 days.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    Integer,
    String,
    Text,
    UniqueConstraint,
    create_engine,
    select,
)
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker
from sqlalchemy.pool import StaticPool
from sqlalchemy.types import TypeDecorator, Uuid

if TYPE_CHECKING:
    from src.ingestion.base import JobPosting
    from src.scoring.llm_matcher import FitResult

log = logging.getLogger(__name__)

FINGERPRINT_DEDUP_WINDOW = timedelta(days=30)


def utcnow() -> datetime:
    return datetime.now(UTC)


class UTCDateTime(TypeDecorator[datetime]):
    """Timezone-aware datetime that always round-trips as UTC (incl. on SQLite)."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Any) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("Naive datetimes are not allowed; use UTC-aware datetimes.")
        return value.astimezone(UTC)

    def process_result_value(self, value: datetime | None, dialect: Any) -> datetime | None:
        if value is None:
            return None
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


class JobStatus(StrEnum):
    # Internal pipeline states (never written to the sheet)
    PENDING_SCORE = "PENDING_SCORE"
    FILTERED = "FILTERED"
    # Tracker states (synced to Google Sheets)
    NEW = "NEW"
    SENT = "SENT"
    SKIPPED = "SKIPPED"
    PREPPING = "PREPPING"
    AWAITING_SUBMIT = "AWAITING_SUBMIT"
    SUBMITTED = "SUBMITTED"


TRACKED_STATUSES = frozenset(
    {
        JobStatus.NEW,
        JobStatus.SENT,
        JobStatus.SKIPPED,
        JobStatus.PREPPING,
        JobStatus.AWAITING_SUBMIT,
        JobStatus.SUBMITTED,
    }
)


class Base(DeclarativeBase):
    pass


class Job(Base):
    __tablename__ = "jobs"
    __table_args__ = (
        UniqueConstraint("source", "company_key", "external_id", name="uq_jobs_source_company_external"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)

    source: Mapped[str] = mapped_column(String(32))
    company_key: Mapped[str] = mapped_column(String(128))
    external_id: Mapped[str] = mapped_column(String(128))
    fingerprint: Mapped[str] = mapped_column(String(64), index=True)

    company: Mapped[str] = mapped_column(String(255))
    title: Mapped[str] = mapped_column(String(512))
    location: Mapped[str | None] = mapped_column(String(512))
    workplace_type: Mapped[str | None] = mapped_column(String(64))
    url: Mapped[str] = mapped_column(Text)
    apply_url: Mapped[str | None] = mapped_column(Text)
    description: Mapped[str] = mapped_column(Text, default="")
    posted_at: Mapped[datetime] = mapped_column(UTCDateTime, index=True)

    status: Mapped[str] = mapped_column(String(32), default=JobStatus.PENDING_SCORE, index=True)
    fit_score: Mapped[int | None] = mapped_column(Integer)
    fit_summary: Mapped[str | None] = mapped_column(Text)
    fit_details: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    filter_reason: Mapped[str | None] = mapped_column(Text)
    score_attempts: Mapped[int] = mapped_column(Integer, default=0)
    scored_at: Mapped[datetime | None] = mapped_column(UTCDateTime)

    sheet_synced: Mapped[bool] = mapped_column(Boolean, default=False)
    # Phase 2 / 3 bookkeeping (created now so no migration is needed later)
    discord_message_id: Mapped[int | None] = mapped_column(BigInteger)
    autofill_screenshot_path: Mapped[str | None] = mapped_column(Text)
    autofill_error: Mapped[str | None] = mapped_column(Text)

    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)

    def __repr__(self) -> str:
        return f"<Job {self.id} {self.company!r} {self.title!r} {self.status}>"


# ---------------------------------------------------------------------------
# Engine / session management
# ---------------------------------------------------------------------------

_engine: Engine | None = None
_SessionLocal: sessionmaker[Session] | None = None


def init_db(database_url: str, *, echo: bool = False) -> Engine:
    """Create the engine + session factory and ensure tables exist. Idempotent."""
    global _engine, _SessionLocal

    kwargs: dict[str, Any] = {"echo": echo, "future": True}
    if database_url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False}
        if ":memory:" in database_url or database_url.rstrip("/") in {"sqlite:", "sqlite+pysqlite:"}:
            kwargs["poolclass"] = StaticPool  # share the single in-memory DB across sessions
    else:
        kwargs.update(pool_pre_ping=True, pool_size=5, max_overflow=5, pool_recycle=1800)

    _engine = create_engine(database_url, **kwargs)
    _SessionLocal = sessionmaker(bind=_engine, expire_on_commit=False)
    Base.metadata.create_all(_engine)
    log.info("Database ready (%s)", _engine.url.render_as_string(hide_password=True))
    return _engine


@contextmanager
def session_scope() -> Iterator[Session]:
    """Transactional scope: commit on success, rollback on error."""
    if _SessionLocal is None:
        raise RuntimeError("Database not initialised; call init_db() first.")
    session = _SessionLocal()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


# ---------------------------------------------------------------------------
# CRUD helpers
# ---------------------------------------------------------------------------


def insert_new_postings(session: Session, postings: Iterable[JobPosting]) -> list[Job]:
    """Insert postings not seen before; return only the newly created rows."""
    postings = list(postings)
    if not postings:
        return []

    existing_keys: set[tuple[str, str, str]] = set()
    for source in {p.source for p in postings}:
        ids = [p.external_id for p in postings if p.source == source]
        for chunk_start in range(0, len(ids), 500):
            rows = session.execute(
                select(Job.source, Job.company_key, Job.external_id).where(
                    Job.source == source, Job.external_id.in_(ids[chunk_start : chunk_start + 500])
                )
            )
            existing_keys.update((r[0], r[1], r[2]) for r in rows)

    fingerprints = list({p.fingerprint for p in postings})
    recent_fps: set[str] = set()
    for chunk_start in range(0, len(fingerprints), 500):
        recent_fps.update(
            session.scalars(
                select(Job.fingerprint).where(
                    Job.fingerprint.in_(fingerprints[chunk_start : chunk_start + 500]),
                    Job.created_at >= utcnow() - FINGERPRINT_DEDUP_WINDOW,
                )
            )
        )

    created: list[Job] = []
    for p in postings:
        key = (p.source, p.company_key, p.external_id)
        if key in existing_keys or p.fingerprint in recent_fps:
            continue
        job = Job(
            source=p.source,
            company_key=p.company_key,
            external_id=p.external_id,
            fingerprint=p.fingerprint,
            company=p.company[:255],
            title=p.title[:512],
            location=(p.location or None) and p.location[:512],
            workplace_type=p.workplace_type,
            url=p.url,
            apply_url=p.apply_url,
            description=p.description,
            posted_at=p.posted_at,
            status=JobStatus.PENDING_SCORE,
        )
        try:
            with session.begin_nested():  # savepoint: a race on one row can't sink the batch
                session.add(job)
                session.flush()
        except IntegrityError:
            log.debug("Duplicate skipped on insert: %s", key)
            continue
        existing_keys.add(key)
        recent_fps.add(p.fingerprint)
        created.append(job)

    log.info("Dedup: %d postings in, %d new", len(postings), len(created))
    return created


def get_jobs_pending_score(session: Session, *, since: datetime, max_attempts: int = 3) -> list[Job]:
    """Jobs still waiting on (or retrying) an LLM score, oldest first."""
    return list(
        session.scalars(
            select(Job)
            .where(
                Job.status == JobStatus.PENDING_SCORE,
                Job.posted_at >= since,
                Job.score_attempts < max_attempts,
            )
            .order_by(Job.posted_at)
        )
    )


def mark_filtered(job_id: uuid.UUID, reason: str) -> None:
    with session_scope() as s:
        job = s.get(Job, job_id)
        if job:
            job.status = JobStatus.FILTERED
            job.filter_reason = reason
            job.scored_at = utcnow()


def record_score(job_id: uuid.UUID, result: FitResult, threshold: int) -> Job | None:
    """Persist an LLM result and move the job to NEW (match) or FILTERED."""
    with session_scope() as s:
        job = s.get(Job, job_id)
        if job is None:
            return None
        job.fit_score = result.score
        job.fit_summary = result.summary
        job.fit_details = result.model_dump()
        job.scored_at = utcnow()
        job.score_attempts += 1
        if result.dealbreakers_triggered:
            job.status = JobStatus.FILTERED
            job.filter_reason = "Dealbreaker: " + "; ".join(result.dealbreakers_triggered)
        elif result.score < threshold:
            job.status = JobStatus.FILTERED
            job.filter_reason = f"Score {result.score} < {threshold}"
        else:
            job.status = JobStatus.NEW
            job.filter_reason = None
        return job


def record_score_failure(job_id: uuid.UUID, error: str) -> None:
    """Count a failed scoring attempt; the job stays PENDING_SCORE for the next run."""
    with session_scope() as s:
        job = s.get(Job, job_id)
        if job:
            job.score_attempts += 1
            job.filter_reason = f"Scoring error: {error[:500]}"


def get_unsynced_matches(session: Session) -> list[Job]:
    return list(
        session.scalars(
            select(Job)
            .where(Job.status.in_(list(TRACKED_STATUSES)), Job.sheet_synced.is_(False))
            .order_by(Job.fit_score.desc())
        )
    )


def mark_sheet_synced(job_ids: Iterable[uuid.UUID]) -> None:
    ids = list(job_ids)
    if not ids:
        return
    with session_scope() as s:
        for job in s.scalars(select(Job).where(Job.id.in_(ids))):
            job.sheet_synced = True


def get_jobs_by_status(
    session: Session, status: JobStatus, *, limit: int | None = None, posted_since: datetime | None = None
) -> list[Job]:
    stmt = select(Job).where(Job.status == status).order_by(Job.fit_score.desc().nulls_last())
    if posted_since is not None:
        stmt = stmt.where(Job.posted_at >= posted_since)
    if limit:
        stmt = stmt.limit(limit)
    return list(session.scalars(stmt))


def get_stuck_prepping() -> list[Job]:
    """Jobs left in PREPPING, e.g. because the bot restarted in the middle of an autofill."""
    with session_scope() as s:
        return get_jobs_by_status(s, JobStatus.PREPPING)


def get_job(job_id: uuid.UUID | str) -> Job | None:
    with session_scope() as s:
        return s.get(Job, uuid.UUID(str(job_id)))


def update_status(job_id: uuid.UUID | str, status: JobStatus, **fields: Any) -> Job | None:
    """Set a job's status (plus optional extra columns). Returns the updated row."""
    with session_scope() as s:
        job = s.get(Job, uuid.UUID(str(job_id)))
        if job is None:
            log.warning("update_status: job %s not found", job_id)
            return None
        job.status = status
        for name, value in fields.items():
            if not hasattr(Job, name):
                raise AttributeError(f"Job has no column {name!r}")
            setattr(job, name, value)
        return job
