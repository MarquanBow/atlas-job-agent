"""Ingestion orchestrator: fan out over every board, isolate failures, apply the UTC cutoff."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from src.config import Settings

from .adzuna import fetch_adzuna_jobs
from .base import BoardNotFound, JobPosting, build_client
from .greenhouse import fetch_greenhouse_jobs
from .lever import fetch_lever_jobs

log = logging.getLogger(__name__)

__all__ = ["IngestionReport", "JobPosting", "collect_postings"]


@dataclass
class IngestionReport:
    cutoff: datetime
    postings: list[JobPosting] = field(default_factory=list)
    fetched_total: int = 0
    boards_ok: int = 0
    errors: dict[str, str] = field(default_factory=dict)  # board label -> error


def _enabled(entries: Iterable[dict[str, Any]], only: set[str] | None) -> list[dict[str, Any]]:
    out = []
    for e in entries:
        if not e.get("enabled", True):
            continue
        if only and e["board_token"].lower() not in only and e.get("name", "").lower() not in only:
            continue
        out.append(e)
    return out


def collect_postings(
    settings: Settings,
    companies_cfg: dict[str, Any],
    *,
    lookback_hours: int | None = None,
    cutoff: datetime | None = None,
    only: Iterable[str] | None = None,
    include_adzuna: bool = True,
) -> IngestionReport:
    """Fetch every configured board concurrently and keep postings newer than the cutoff.

    A failing board is logged and recorded in `report.errors`; it never aborts the scan.
    """
    if cutoff is None:
        cutoff = datetime.now(UTC) - timedelta(hours=lookback_hours or settings.lookback_hours)
    hours = round((datetime.now(UTC) - cutoff).total_seconds() / 3600, 1)
    report = IngestionReport(cutoff=cutoff)
    only_set = {o.strip().lower() for o in only} if only else None
    retries = settings.http_max_retries

    tasks: list[tuple[str, Callable[[Any], list[JobPosting]]]] = []
    for c in _enabled(companies_cfg.get("greenhouse", []), only_set):
        tasks.append(
            (f"greenhouse/{c['board_token']}",
             lambda cl, c=c: fetch_greenhouse_jobs(cl, c["board_token"], c.get("name"), retries=retries))
        )
    for c in _enabled(companies_cfg.get("lever", []), only_set):
        tasks.append(
            (f"lever/{c['board_token']}",
             lambda cl, c=c: fetch_lever_jobs(
                 cl, c["board_token"], c.get("name"), region=c.get("region", "global"), retries=retries))
        )

    adzuna_cfg = companies_cfg.get("adzuna") or {}
    if include_adzuna and not only_set and adzuna_cfg.get("enabled", True):
        if settings.adzuna_enabled:
            for q in adzuna_cfg.get("queries", []):
                label = f"adzuna/{q['what']}" + (f" @ {q['where']}" if q.get("where") else "")
                tasks.append(
                    (label,
                     lambda cl, q=q: fetch_adzuna_jobs(
                         cl,
                         app_id=settings.adzuna_app_id,  # type: ignore[arg-type]
                         app_key=settings.adzuna_app_key,  # type: ignore[arg-type]
                         country=settings.adzuna_country,
                         query=q,
                         max_pages=adzuna_cfg.get("max_pages", 2),
                         results_per_page=adzuna_cfg.get("results_per_page", 50),
                         retries=retries,
                     ))
                )
        else:
            log.info("Adzuna disabled (ADZUNA_APP_ID / ADZUNA_APP_KEY not set)")

    if not tasks:
        log.warning("No boards configured/enabled — nothing to ingest")
        return report

    log.info("Ingesting %d sources (cutoff %s UTC, %sh lookback)", len(tasks), cutoff.isoformat(timespec="seconds"), hours)
    with build_client(settings.http_timeout_seconds) as client, ThreadPoolExecutor(
        max_workers=max(1, settings.ingest_max_workers)
    ) as pool:
        futures = {pool.submit(fn, client): label for label, fn in tasks}
        for fut in as_completed(futures):
            label = futures[fut]
            try:
                postings = fut.result()
            except BoardNotFound:
                report.errors[label] = "board not found (404) — check board_token"
                log.warning("%s: board not found (404) — check board_token in target_companies.json", label)
                continue
            except Exception as exc:
                report.errors[label] = f"{type(exc).__name__}: {exc}"
                log.error("%s: ingestion failed: %s", label, exc, exc_info=log.isEnabledFor(logging.DEBUG))
                continue
            fresh = [p for p in postings if p.posted_at >= cutoff and p.url and p.title]
            report.fetched_total += len(postings)
            report.boards_ok += 1
            report.postings.extend(fresh)
            log.info("%s: %d fetched, %d within %sh", label, len(postings), len(fresh), hours)

    log.info(
        "Ingestion done: %d/%d sources OK, %d fetched, %d fresh",
        report.boards_ok, len(tasks), report.fetched_total, len(report.postings),
    )
    return report
