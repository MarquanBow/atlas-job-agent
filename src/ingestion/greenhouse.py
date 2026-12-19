"""Greenhouse public Job Board API.

Docs: https://developers.greenhouse.io/job-board.html
GET https://boards-api.greenhouse.io/v1/boards/{board_token}/jobs?content=true
"""

from __future__ import annotations

import logging

import httpx

from .base import JobPosting, fetch_json, html_to_text, parse_iso_datetime

log = logging.getLogger(__name__)

API_URL = "https://boards-api.greenhouse.io/v1/boards/{token}/jobs"


def _workplace_from_location(location: str | None) -> str | None:
    loc = (location or "").lower()
    if "remote" in loc:
        return "remote"
    if "hybrid" in loc:
        return "hybrid"
    return None


def fetch_greenhouse_jobs(
    client: httpx.Client, board_token: str, company_name: str | None = None, *, retries: int = 3
) -> list[JobPosting]:
    data = fetch_json(client, API_URL.format(token=board_token), params={"content": "true"}, retries=retries)
    postings: list[JobPosting] = []
    for raw in data.get("jobs", []):
        try:
            # `first_published` is the true post date; `updated_at` is a fallback for
            # older boards (it moves on edits, but DB dedup prevents re-alerting).
            posted = parse_iso_datetime(raw.get("first_published")) or parse_iso_datetime(raw.get("updated_at"))
            if posted is None:
                log.debug("greenhouse/%s: job %s has no date, skipping", board_token, raw.get("id"))
                continue
            location = (raw.get("location") or {}).get("name")
            postings.append(
                JobPosting(
                    source="greenhouse",
                    company_key=board_token,
                    company=raw.get("company_name") or company_name or board_token,
                    external_id=str(raw["id"]),
                    title=(raw.get("title") or "").strip(),
                    url=raw.get("absolute_url") or "",
                    apply_url=raw.get("absolute_url"),
                    posted_at=posted,
                    # Greenhouse double-encodes: entity-escaped HTML inside JSON.
                    description=html_to_text(raw.get("content"), unescape_first=True),
                    location=location,
                    workplace_type=_workplace_from_location(location),
                )
            )
        except Exception:  # one malformed job must not drop the board
            log.exception("greenhouse/%s: failed to parse job %s", board_token, raw.get("id"))
    return postings
