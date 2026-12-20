"""Google Sheets tracker: append matched jobs and keep their status in sync.

The sheet is keyed by the DB job UUID in column A, so rows can be re-sorted or
filtered by hand without breaking status updates.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import gspread
from gspread.utils import rowcol_to_a1
from requests.exceptions import RequestException
from tenacity import (
    before_sleep_log,
    retry,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential_jitter,
)

from src.config import ConfigError, Settings
from src.db import Job, JobStatus

log = logging.getLogger(__name__)

HEADERS = [
    "Job ID",
    "Found (UTC)",
    "Company",
    "Title",
    "Location",
    "Workplace",
    "Fit Score",
    "Skill Match",
    "Status",
    "Source",
    "Posted (UTC)",
    "Job URL",
    "Summary",
    "Matched Skills",
    "Last Updated (UTC)",
]
COL_ID = HEADERS.index("Job ID") + 1
COL_STATUS = HEADERS.index("Status") + 1
COL_UPDATED = HEADERS.index("Last Updated (UTC)") + 1


def _retryable(exc: BaseException) -> bool:
    if isinstance(exc, gspread.exceptions.APIError):
        code = getattr(exc.response, "status_code", 0)
        return code == 429 or code >= 500
    return isinstance(exc, RequestException)


_sheets_retry = retry(
    reraise=True,
    stop=stop_after_attempt(5),
    wait=wait_exponential_jitter(initial=2, max=60),
    retry=retry_if_exception(_retryable),
    before_sleep=before_sleep_log(log, logging.WARNING),
)


def load_service_account_info(raw: str) -> dict[str, Any]:
    """Accept raw JSON, base64-encoded JSON, or a path to the key file."""
    raw = raw.strip()
    if raw.startswith("{"):
        return json.loads(raw)
    path = Path(raw)
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    try:
        return json.loads(base64.b64decode(raw, validate=True))
    except (binascii.Error, ValueError) as exc:
        raise ConfigError(
            "GOOGLE_SERVICE_ACCOUNT_JSON must be raw JSON, base64 JSON, or a path to the key file"
        ) from exc


def _ts(dt: datetime | None = None) -> str:
    return (dt or datetime.now(UTC)).astimezone(UTC).strftime("%Y-%m-%d %H:%M")


def _skill_match(details: dict[str, Any]) -> str:
    """e.g. '4/5 required · 75% overall' from the stored FitResult; blank if nothing was extracted."""
    parts = []
    if total := details.get("skills_required_count"):
        parts.append(f"{details.get('skills_matched_count', 0)}/{total} required")
    if (coverage := details.get("skill_coverage")) is not None:
        parts.append(f"{coverage:.0%} overall")
    return " · ".join(parts)


def job_to_row(job: Job) -> list[Any]:
    details = job.fit_details or {}
    return [
        str(job.id),
        _ts(job.created_at),
        job.company,
        job.title,
        job.location or "",
        job.workplace_type or "",
        job.fit_score if job.fit_score is not None else "",
        _skill_match(details),
        str(job.status),
        job.source,
        _ts(job.posted_at),
        job.url,
        job.fit_summary or "",
        ", ".join(details.get("matched_skills") or []),
        _ts(),
    ]


class SheetsTracker:
    def __init__(self, settings: Settings):
        settings.validate("sheets")
        self._settings = settings
        self._ws: gspread.Worksheet | None = None

    @property
    def worksheet(self) -> gspread.Worksheet:
        if self._ws is None:
            self._ws = self._open()
        return self._ws

    @_sheets_retry
    def _open(self) -> gspread.Worksheet:
        info = load_service_account_info(self._settings.google_service_account_json)  # type: ignore[arg-type]
        gc = gspread.service_account_from_dict(info)
        spreadsheet = gc.open_by_key(self._settings.google_sheet_id)  # type: ignore[arg-type]
        tab = self._settings.google_sheet_tab
        try:
            ws = spreadsheet.worksheet(tab)
        except gspread.WorksheetNotFound:
            log.info("Creating worksheet %r", tab)
            ws = spreadsheet.add_worksheet(title=tab, rows=1000, cols=len(HEADERS))
        if ws.row_values(1) != HEADERS:
            ws.update([HEADERS], "A1", value_input_option="RAW")
            ws.freeze(rows=1)
        return ws

    @_sheets_retry
    def append_jobs(self, jobs: Sequence[Job]) -> int:
        """Append jobs (skipping any whose ID is already in the sheet). Returns rows written."""
        if not jobs:
            return 0
        ws = self.worksheet
        existing = set(ws.col_values(COL_ID)[1:])
        rows = [job_to_row(j) for j in jobs if str(j.id) not in existing]
        if rows:
            # RAW so a job title like "=HYPERLINK(...)" can never execute as a formula.
            ws.append_rows(rows, value_input_option="RAW", insert_data_option="INSERT_ROWS")
        log.info("Sheets: appended %d row(s) (%d already present)", len(rows), len(jobs) - len(rows))
        return len(rows)

    @_sheets_retry
    def update_status(self, job_id: uuid.UUID | str, status: JobStatus) -> bool:
        """Update the Status cell for a job. Returns False if the job isn't in the sheet."""
        ws = self.worksheet
        cell = ws.find(str(job_id), in_column=COL_ID)
        if cell is None:
            log.warning("Sheets: job %s not found; status %s not synced", job_id, status)
            return False
        ws.batch_update(
            [
                {"range": rowcol_to_a1(cell.row, COL_STATUS), "values": [[str(status)]]},
                {"range": rowcol_to_a1(cell.row, COL_UPDATED), "values": [[_ts()]]},
            ],
            value_input_option="RAW",
        )
        log.info("Sheets: job %s -> %s", job_id, status)
        return True
