"""Lever public Postings API.

Docs: https://github.com/lever/postings-api
GET https://api.lever.co/v0/postings/{site}?mode=json   (EU: api.eu.lever.co)
"""

from __future__ import annotations

import logging
from typing import Any

import httpx

from .base import JobPosting, fetch_json, html_to_text, parse_epoch_ms

log = logging.getLogger(__name__)

API_URLS = {
    "global": "https://api.lever.co/v0/postings/{site}",
    "eu": "https://api.eu.lever.co/v0/postings/{site}",
}


def _build_description(raw: dict[str, Any]) -> str:
    parts = [raw.get("descriptionPlain") or html_to_text(raw.get("description"))]
    for section in raw.get("lists") or []:
        heading = (section.get("text") or "").strip()
        body = html_to_text(section.get("content"))
        if heading or body:
            parts.append(f"{heading}\n{body}".strip())
    parts.append(raw.get("additionalPlain") or html_to_text(raw.get("additional")))
    return "\n\n".join(p.strip() for p in parts if p and p.strip())


def _location(raw: dict[str, Any]) -> str | None:
    cats = raw.get("categories") or {}
    all_locs = cats.get("allLocations") or []
    if len(all_locs) > 1:
        return " / ".join(all_locs)
    return cats.get("location") or (all_locs[0] if all_locs else None)


def fetch_lever_jobs(
    client: httpx.Client,
    site: str,
    company_name: str | None = None,
    *,
    region: str = "global",
    retries: int = 3,
) -> list[JobPosting]:
    url = API_URLS.get(region, API_URLS["global"]).format(site=site)
    data = fetch_json(client, url, params={"mode": "json"}, retries=retries)
    postings: list[JobPosting] = []
    for raw in data or []:
        try:
            posted = parse_epoch_ms(raw.get("createdAt"))
            if posted is None:
                continue
            workplace = (raw.get("workplaceType") or "").lower() or None
            if workplace in {"unspecified", ""}:
                workplace = None
            elif workplace == "on-site":
                workplace = "onsite"
            postings.append(
                JobPosting(
                    source="lever",
                    company_key=site,
                    company=company_name or site,
                    external_id=str(raw["id"]),
                    title=(raw.get("text") or "").strip(),
                    url=raw.get("hostedUrl") or "",
                    apply_url=raw.get("applyUrl") or raw.get("hostedUrl"),
                    posted_at=posted,
                    description=_build_description(raw),
                    location=_location(raw),
                    workplace_type=workplace,
                )
            )
        except Exception:
            log.exception("lever/%s: failed to parse posting %s", site, raw.get("id"))
    return postings
