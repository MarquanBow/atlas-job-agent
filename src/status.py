"""Single entry point for job status changes: validates the transition, writes the
DB, then mirrors the new status to Google Sheets (best-effort).

The Discord bot, the daily cron and the autofill runner all go through
`transition()` so the DB and the Sheet can't drift apart by code path.
"""

from __future__ import annotations

import logging
import threading
import uuid
from typing import Any

from src import db
from src.config import Settings
from src.db import Job, JobStatus

log = logging.getLogger(__name__)

S = JobStatus
ALLOWED_TRANSITIONS: dict[JobStatus, frozenset[JobStatus]] = {
    S.NEW: frozenset({S.SENT, S.SKIPPED, S.PREPPING, S.SUBMITTED}),
    S.SENT: frozenset({S.SKIPPED, S.PREPPING, S.SUBMITTED}),
    # PREPPING -> SENT lets a failed autofill drop back so it can be retried.
    S.PREPPING: frozenset({S.AWAITING_SUBMIT, S.SENT, S.SKIPPED, S.SUBMITTED}),
    S.AWAITING_SUBMIT: frozenset({S.SUBMITTED, S.SKIPPED, S.PREPPING}),
    S.SKIPPED: frozenset({S.PREPPING, S.SUBMITTED}),  # change of heart
    S.SUBMITTED: frozenset(),
}


class InvalidTransition(Exception):
    def __init__(self, job: Job, target: JobStatus):
        super().__init__(f"Job is {job.status}; can't move to {target}")
        self.current = JobStatus(job.status)
        self.target = target


class JobNotFound(LookupError):
    pass


_sheets_lock = threading.Lock()
_sheets: Any = None  # lazily-created SheetsTracker, shared across calls


def _sync_sheet(settings: Settings, job_id: uuid.UUID, status: JobStatus) -> None:
    """Mirror a status to the Sheet. Never raises: the DB is the source of truth."""
    global _sheets
    if not (settings.google_service_account_json and settings.google_sheet_id):
        log.debug("Sheets not configured; skipping status sync for %s", job_id)
        return
    try:
        with _sheets_lock:
            if _sheets is None:
                from src.sheets import SheetsTracker

                _sheets = SheetsTracker(settings)
            _sheets.update_status(job_id, status)
    except Exception:
        log.exception("Sheets status sync failed for %s -> %s (DB is updated)", job_id, status)


def transition(
    settings: Settings,
    job_id: uuid.UUID | str,
    target: JobStatus,
    *,
    sync_sheet: bool = True,
    **fields: Any,
) -> Job:
    """Move a job to `target` (plus optional extra columns). Raises InvalidTransition/JobNotFound."""
    job_uuid = uuid.UUID(str(job_id))
    with db.session_scope() as s:
        job = s.get(Job, job_uuid)
        if job is None:
            raise JobNotFound(str(job_uuid))
        current = JobStatus(job.status)
        if target != current and target not in ALLOWED_TRANSITIONS.get(current, frozenset()):
            raise InvalidTransition(job, target)
        job.status = target
        for name, value in fields.items():
            if not hasattr(Job, name):
                raise AttributeError(f"Job has no column {name!r}")
            setattr(job, name, value)
    log.info("Job %s: %s -> %s", job_uuid, current, target)
    if sync_sheet and target != current:
        _sync_sheet(settings, job_uuid, target)
    return job
