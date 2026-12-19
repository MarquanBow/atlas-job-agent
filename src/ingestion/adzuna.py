"""Adzuna search API (optional fallback source).

Docs: https://developer.adzuna.com/docs/search
GET https://api.adzuna.com/v1/api/jobs/{country}/search/{page}

Note: Adzuna returns a truncated description snippet, so its scores lean on
title/company/location more than full-text ATS postings do.
"""

from __future__ import annotations

import logging
from typing import Any

import httpx

from .base import JobPosting, fetch_json, html_to_text, parse_iso_datetime

log = logging.getLogger(__name__)

API_URL = "https://api.adzuna.com/v1/api/jobs/{country}/search/{page}"


def fetch_adzuna_jobs(
    client: httpx.Client,
    *,
    app_id: str,
    app_key: str,
    country: str,
    query: dict[str, Any],
    max_pages: int = 2,
    results_per_page: int = 50,
    retries: int = 3,
) -> list[JobPosting]:
    postings: list[JobPosting] = []
    for page in range(1, max_pages + 1):
        params: dict[str, Any] = {
            "app_id": app_id,
            "app_key": app_key,
            "what": query["what"],
            "max_days_old": 1,
            "sort_by": "date",
            "results_per_page": results_per_page,
            "content-type": "application/json",
        }
        if query.get("where"):
            params["where"] = query["where"]
        if query.get("distance_km"):
            params["distance"] = query["distance_km"]

        data = fetch_json(client, API_URL.format(country=country, page=page), params=params, retries=retries)
        results = data.get("results") or []
        for raw in results:
            try:
                posted = parse_iso_datetime(raw.get("created"))
                if posted is None:
                    continue
                postings.append(
                    JobPosting(
                        source="adzuna",
                        company_key="adzuna",
                        company=((raw.get("company") or {}).get("display_name") or "Unknown").strip(),
                        external_id=str(raw["id"]),
                        title=html_to_text(raw.get("title")),
                        url=raw.get("redirect_url") or "",
                        posted_at=posted,
                        description=html_to_text(raw.get("description")),
                        location=(raw.get("location") or {}).get("display_name"),
                    )
                )
            except Exception:
                log.exception("adzuna: failed to parse result %s", raw.get("id"))
        if len(results) < results_per_page:
            break
    return postings
