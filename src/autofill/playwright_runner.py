"""Autofill dispatcher: open the form, fill what's safe, STOP, screenshot.

It never submits (see `guard.py`). What happens after the stop depends on the mode:
  - PLAYWRIGHT_HEADLESS=true:  the browser closes and the filled form is gone. The human
    applies at `form_url`, using the screenshot and drafted answers as a reference.
  - PLAYWRIGHT_HEADLESS=false: the filled window stays open for the human to finish and submit.

Test a form without Discord or the database:
    python -m src.autofill.playwright_runner greenhouse reddit 8263445
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from playwright.async_api import Browser, Page, Playwright, async_playwright

from src.config import Settings, configure_logging, load_candidate_profile

from . import greenhouse_filler, lever_filler
from .answers import AnswerDrafter, load_resume_text
from .form import FillReport, FormSession, FormUnavailable
from .guard import SubmitGuard

log = logging.getLogger("atlas.autofill")

RUN_TIMEOUT_SECONDS = 300

Filler = Callable[[FormSession], Awaitable[None]]


class UnsupportedSource(RuntimeError):
    """No filler for this job's source (e.g. Adzuna redirects)."""


@dataclass
class AutofillResult:
    form_url: str
    screenshot_path: Path
    report: FillReport
    window_open: bool


def _resolve(job: dict[str, Any]) -> tuple[str, Filler]:
    if job["source"] == "greenhouse":
        return greenhouse_filler.form_url(job["company_key"], job["external_id"]), greenhouse_filler.fill
    if job["source"] == "lever":
        url = job.get("apply_url") or f"https://jobs.lever.co/{job['company_key']}/{job['external_id']}/apply"
        return url, lever_filler.fill
    raise UnsupportedSource(f"Autofill supports Greenhouse and Lever, not {job['source']}.")


class AutofillRunner:
    """Runs one autofill at a time (Chromium is memory-hungry) and owns handed-over windows."""

    def __init__(self, settings: Settings):
        self._settings = settings
        self._profile = load_candidate_profile(settings)
        self._drafter = AnswerDrafter(settings, self._profile, load_resume_text(settings.resume_path))
        self._lock = asyncio.Lock()
        self._playwright: Playwright | None = None
        self._windows: dict[str, Browser] = {}

    async def run(self, job: dict[str, Any]) -> AutofillResult:
        """Fill one application. `job` needs id, source, company_key, external_id, company, title, description."""
        url, fill = _resolve(job)
        async with self._lock, asyncio.timeout(RUN_TIMEOUT_SECONDS):
            return await self._run(str(job["id"]), job, url, fill)

    async def _run(self, job_id: str, job: dict[str, Any], url: str, fill: Filler) -> AutofillResult:
        if self._playwright is None:
            self._playwright = await async_playwright().start()
        await self.close_window(job_id)  # a re-run replaces the old window
        headless = self._settings.playwright_headless
        browser = await self._playwright.chromium.launch(headless=headless)
        handed_over = False
        try:
            context = await browser.new_context(
                viewport={"width": 1100, "height": 900}, locale="en-US", service_workers="block"
            )
            guard = SubmitGuard()
            await guard.install(context)
            page = await context.new_page()
            log.info("Opening %s", url)
            response = await page.goto(url, wait_until="domcontentloaded", timeout=45000)
            if response is not None and response.status in (404, 410):
                raise FormUnavailable("The posting has closed (page not found).")

            session = FormSession(page, job, self._profile, self._settings.resume_path, self._drafter)
            await fill(session)

            # ---- HARD STOP: nothing below this line fills or clicks anything. ----
            screenshot = await self._screenshot(page, job_id)
            if not headless:
                await guard.release(context, page)
                self._windows[job_id] = browser
                handed_over = True
            report = session.report
            log.info("Stopped before submit: %d filled, %d drafted, %d left for you, resume %s",
                     len(report.filled), len(report.drafts), len(report.needs_you),
                     "attached" if report.resume_attached else "NOT attached")
            return AutofillResult(url, screenshot, report, handed_over)
        finally:
            if not handed_over:
                await browser.close()

    async def _screenshot(self, page: Page, job_id: str) -> Path:
        self._settings.screenshot_dir.mkdir(parents=True, exist_ok=True)
        path = self._settings.screenshot_dir / f"{job_id}.jpg"
        await page.evaluate("document.activeElement?.blur(); window.scrollTo(0, 0)")
        await page.screenshot(path=path, full_page=True, type="jpeg", quality=80)
        return path

    async def close_window(self, job_id: str) -> None:
        if browser := self._windows.pop(job_id, None):
            await browser.close()

    async def close(self) -> None:
        for job_id in list(self._windows):
            await self.close_window(job_id)
        if self._playwright is not None:
            await self._playwright.stop()
            self._playwright = None


async def _cli(args: argparse.Namespace) -> int:
    runner = AutofillRunner(Settings.from_env())
    job = {
        "id": uuid.uuid4(), "source": args.source, "company_key": args.company, "external_id": args.job_id,
        "company": args.company, "title": "", "description": "",
    }
    try:
        result = await runner.run(job)
        print(f"\nForm: {result.form_url}\nScreenshot: {result.screenshot_path}")
        for label, value in result.report.filled:
            print(f"  filled     {label[:60]}: {value}")
        for label, value in result.report.drafts:
            print(f"  DRAFT      {label}\n             {value}")
        for label in result.report.needs_you:
            print(f"  NEEDS YOU  {label}")
        if result.window_open:
            await asyncio.to_thread(input, "\nWindow is open; press Enter here to close it. ")
    finally:
        await runner.close()
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Fill one application form and stop before submit")
    parser.add_argument("source", choices=["greenhouse", "lever"])
    parser.add_argument("company", help="board token / Lever site, e.g. reddit")
    parser.add_argument("job_id")
    configure_logging()
    sys.exit(asyncio.run(_cli(parser.parse_args())))
