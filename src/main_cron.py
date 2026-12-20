"""Daily entrypoint: ingest -> dedup -> score -> sheet -> notify.

    python -m src.main_cron                 # full production run
    python -m src.main_cron --dry-run       # no DB/Sheets/Discord writes; prints matches
    python -m src.main_cron --help

Exit codes: 0 = success (even with some failed boards), 1 = config error,
2 = every source failed or an unrecoverable stage error.
"""

from __future__ import annotations

import argparse
import logging
import sys
import time
from datetime import UTC, datetime, timedelta

from src import db
from src.config import (
    ConfigError,
    Settings,
    configure_logging,
    load_candidate_profile,
    load_target_companies,
)
from src.db import JobStatus
from src.ingestion import collect_postings
from src.notifier import JobDigestItem, get_notifier
from src.scoring import LLMMatcher
from src.status import transition

log = logging.getLogger("atlas.cron")

# Abort scoring after this many consecutive LLM failures (bad key, quota exhausted, outage).
MAX_CONSECUTIVE_LLM_FAILURES = 5


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="atlas-cron", description="A.T.L.A.S. daily job scan")
    p.add_argument("--dry-run", action="store_true",
                   help="Use a throwaway in-memory DB and skip Sheets/Discord. Prints matches to the console.")
    p.add_argument("--use-db", action="store_true",
                   help="With --dry-run, still read/write DATABASE_URL (dedup persists between runs).")
    p.add_argument("--skip-scoring", action="store_true", help="Stop after ingestion + dedup (no LLM calls).")
    p.add_argument("--limit", type=int, default=None, help="Max jobs to send to the LLM this run.")
    p.add_argument("--companies", type=str, default=None,
                   help="Comma-separated board tokens/names to scan (disables Adzuna). e.g. stripe,vercel")
    p.add_argument("--lookback-hours", type=int, default=None, help="Override LOOKBACK_HOURS for this run.")
    p.add_argument("--no-adzuna", action="store_true", help="Skip Adzuna even if configured.")
    p.add_argument("--skip-sheets", action="store_true",
                   help="Real run without Google Sheets (e.g. to test Discord before Sheets is set up).")
    p.add_argument("--scheduled", action="store_true",
                   help="Daily-schedule mode: exit unless it's DAILY_RUN_HOUR in TIMEZONE (DST guard), and "
                        "scan everything posted since that hour yesterday.")
    p.add_argument("-v", "--verbose", action="store_true", help="DEBUG logging.")
    return p.parse_args(argv)


def run(args: argparse.Namespace) -> int:
    started = time.monotonic()
    settings = Settings.from_env()
    configure_logging("DEBUG" if args.verbose else settings.log_level)
    log.info("A.T.L.A.S. daily scan starting%s", " (DRY RUN)" if args.dry_run else "")
    log.debug("Settings: %s", settings.redacted())

    # ---- window ----------------------------------------------------------
    if args.scheduled:
        local_now = datetime.now(settings.tz)
        if local_now.hour != settings.daily_run_hour:
            # The UTC cron fires at both possible UTC hours; only the one that is
            # DAILY_RUN_HOUR locally does the work (handles daylight saving).
            log.info("Scheduled trigger at %s %s is not %02d:00 locally; skipping",
                     local_now.strftime("%H:%M"), settings.timezone, settings.daily_run_hour)
            return 0
        # Anchored to the run hour, so a late start can't leave a gap between days.
        anchor = local_now.replace(minute=0, second=0, microsecond=0)
        cutoff = (anchor - timedelta(hours=args.lookback_hours or settings.lookback_hours)).astimezone(UTC)
    else:
        cutoff = datetime.now(UTC) - timedelta(hours=args.lookback_hours or settings.lookback_hours)
    log.info("Window: jobs posted since %s (%s)",
             cutoff.astimezone(settings.tz).strftime("%a %b %d %I:%M %p"), settings.timezone)

    # ---- validate only what this run needs -------------------------------
    features: list[str] = []
    if not args.skip_scoring:
        features.append("llm")
    if not args.dry_run:
        features += ["db"] if args.skip_sheets else ["db", "sheets"]
    elif args.use_db:
        features.append("db")
    settings.validate(*features)

    profile = load_candidate_profile(settings)
    companies = load_target_companies(settings)

    db_url = settings.database_url if (not args.dry_run or args.use_db) else "sqlite+pysqlite:///:memory:"
    db.init_db(db_url)  # type: ignore[arg-type]

    # ---- 1. ingest -------------------------------------------------------
    only = [c for c in args.companies.split(",") if c.strip()] if args.companies else None
    report = collect_postings(
        settings,
        companies,
        cutoff=cutoff,
        only=only,
        include_adzuna=not args.no_adzuna,
    )
    if report.errors and report.boards_ok == 0:
        log.error("Every source failed; aborting. Errors: %s", report.errors)
        return 2

    # ---- 2. dedup --------------------------------------------------------
    with db.session_scope() as s:
        new_jobs = db.insert_new_postings(s, report.postings)
    if args.skip_scoring:
        log.info("--skip-scoring: %d new job(s) stored, stopping before LLM", len(new_jobs))
        _print_new_jobs(new_jobs)
        return 0

    # ---- 3. score --------------------------------------------------------
    # Includes jobs from previous runs whose scoring failed (retried up to 3 times).
    since = datetime.now(UTC) - timedelta(hours=(args.lookback_hours or settings.lookback_hours) * 2)
    with db.session_scope() as s:
        pending = db.get_jobs_pending_score(s, since=since)

    matcher = LLMMatcher(settings, profile, companies.get("prefilters"))
    budget = args.limit if args.limit is not None else settings.max_jobs_to_score
    stats = {"prefiltered": 0, "scored": 0, "matched": 0, "failed": 0, "deferred": 0}
    consecutive_failures = 0

    for job in pending:
        job_view = {
            "company": job.company, "title": job.title, "location": job.location,
            "workplace_type": job.workplace_type, "source": job.source, "description": job.description,
        }
        if reason := matcher.prefilter(job_view):
            db.mark_filtered(job.id, reason)
            stats["prefiltered"] += 1
            log.debug("Filtered %s @ %s: %s", job.title, job.company, reason)
            continue
        if stats["scored"] + stats["failed"] >= budget:
            stats["deferred"] += 1  # stays PENDING_SCORE for the next run
            continue
        try:
            result = matcher.score(job_view)
        except Exception as exc:
            stats["failed"] += 1
            consecutive_failures += 1
            db.record_score_failure(job.id, f"{type(exc).__name__}: {exc}")
            log.error("Scoring failed for %s @ %s: %s", job.title, job.company, exc)
            if consecutive_failures >= MAX_CONSECUTIVE_LLM_FAILURES:
                log.error("%d consecutive LLM failures — stopping scoring for this run "
                          "(check API key / quota). Remaining jobs will retry next run.", consecutive_failures)
                break
            continue
        consecutive_failures = 0
        stats["scored"] += 1
        updated = db.record_score(job.id, result, settings.fit_score_threshold)
        coverage = f"{result.skill_coverage:.0%}" if result.skill_coverage is not None else "n/a"
        breakdown = (f"(llm {result.llm_score}, req {result.skills_matched_count}/{result.skills_required_count},"
                     f" cov {coverage})")
        if updated and updated.status == JobStatus.NEW:
            stats["matched"] += 1
            log.info("MATCH %3d %-26s %s @ %s", result.score, breakdown, job.title, job.company)
        else:
            log.info("skip  %3d %-26s %s @ %s%s", result.score, breakdown, job.title, job.company,
                     f" [{', '.join(result.dealbreakers_triggered)}]" if result.dealbreakers_triggered else "")

    log.info("Scoring: %s", stats)

    # ---- 4. sheet --------------------------------------------------------
    with db.session_scope() as s:
        unsynced = db.get_unsynced_matches(s)
    if args.dry_run or args.skip_sheets:
        log.info("%s: not appending %d row(s) to Google Sheets",
                 "DRY RUN" if args.dry_run else "--skip-sheets", len(unsynced))
    elif unsynced:
        try:
            from src.sheets import SheetsTracker

            written_ids = [j.id for j in unsynced]
            SheetsTracker(settings).append_jobs(unsynced)
            db.mark_sheet_synced(written_ids)
        except Exception:
            # Not fatal: rows stay sheet_synced=False and are retried next run.
            log.exception("Google Sheets sync failed; will retry next run")

    # ---- 5. notify -------------------------------------------------------
    # Only this window's matches: older NEW leftovers are never sent late.
    with db.session_scope() as s:
        to_notify = db.get_jobs_by_status(s, JobStatus.NEW, posted_since=cutoff)
    notifier = get_notifier(settings, dry_run=args.dry_run)
    try:
        delivered = notifier.send_digest([JobDigestItem.from_job(j) for j in to_notify], since=cutoff)
    except Exception:
        log.exception("Notifier failed; matches remain NEW and will be re-sent next run")
        delivered = {}

    if notifier.is_live and not args.dry_run:
        for job_id, message_id in delivered.items():
            try:
                transition(settings, job_id, JobStatus.SENT, sync_sheet=not args.skip_sheets,
                           discord_message_id=message_id)
            except Exception:
                log.exception("Couldn't mark %s as SENT", job_id)

    log.info(
        "Done in %.1fs: %d fresh postings, %d new, %d matched, %d source error(s)",
        time.monotonic() - started, len(report.postings), len(new_jobs), stats["matched"], len(report.errors),
    )
    for label, err in sorted(report.errors.items()):
        log.warning("  source error %s: %s", label, err)
    return 0


def _print_new_jobs(jobs: list[db.Job]) -> None:
    for j in sorted(jobs, key=lambda j: j.posted_at, reverse=True):
        print(f"  {j.posted_at:%Y-%m-%d %H:%M}  {j.source:<10} {j.company:<14.14} {j.title[:60]:<60}  {j.location or ''}")


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        return run(args)
    except ConfigError as exc:
        configure_logging()
        log.error("Configuration error: %s", exc)
        return 1
    except Exception:
        log.exception("Unhandled error in daily scan")
        return 2


if __name__ == "__main__":
    sys.exit(main())
