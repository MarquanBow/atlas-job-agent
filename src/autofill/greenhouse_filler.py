"""Fills Greenhouse application forms (job-boards.greenhouse.io)."""

from __future__ import annotations

import logging
import re

from playwright.async_api import Locator
from playwright.async_api import TimeoutError as PlaywrightTimeout

from .answers import choice_answer, profile_text
from .form import FormSession, FormUnavailable, clean_label
from .guard import click_option

log = logging.getLogger(__name__)

# Works for every board, including companies that embed Greenhouse in their own careers site.
FORM_URL = "https://job-boards.greenhouse.io/embed/job_app?for={board}&token={job_id}"

_COLLECT_JS = r"""
form => [...form.querySelectorAll('input[id], textarea[id]')].filter(el =>
    el.type !== 'hidden' && el.type !== 'file' && el.getClientRects().length
    && !el.id.startsWith('iti-') && !el.id.startsWith('g-recaptcha')
  ).map(el => {
    const group = el.closest('fieldset')?.querySelector('legend')?.innerText || '';
    const own = el.labels?.[0]?.innerText || el.getAttribute('aria-label') || '';
    const choice = el.type === 'checkbox' || el.type === 'radio';
    return {
      id: el.id,
      kind: el.getAttribute('role') === 'combobox' ? 'select' : choice ? 'check' : 'text',
      label: (choice && group) || own,
      required: el.required || el.getAttribute('aria-required') === 'true' || /\*/.test(group || own),
    };
  })
"""


def form_url(board: str, job_id: str) -> str:
    return FORM_URL.format(board=board, job_id=job_id)


def _by_id(session: FormSession, element_id: str) -> Locator:
    return session.page.locator(f'[id="{element_id}"]').first


async def _select(
    session: FormSession, element_id: str, label: str, query: str, pattern: str, *, required: bool = True
) -> None:
    """Type into a react-select and click the first option matching `pattern`."""
    box = _by_id(session, element_id)
    try:
        await box.click(timeout=5000)
        await box.press_sequentially(query, delay=30)
        options = session.page.locator(f'[id^="react-select-{element_id}-option"]')
        match = options.filter(has_text=re.compile(pattern, re.IGNORECASE)).first
        await match.wait_for(state="visible", timeout=8000)
        text = clean_label(await match.inner_text())
        await click_option(match)
        session.report.filled.append((clean_label(label), text))
    except PlaywrightTimeout:
        log.info("No option matching %r for %r", query, clean_label(label)[:60])
        await box.press("Escape")
        session.need_human(label, required)


async def _attach_resume(session: FormSession) -> None:
    payload = session.resume_payload()
    if payload is None:
        session.need_human("Resume/CV")
        return
    await session.page.locator("input#resume").set_input_files(payload)
    try:
        # The filename only appears once the upload has gone through.
        await session.page.get_by_text(payload["name"]).first.wait_for(state="visible", timeout=30000)
        session.report.resume_attached = True
    except PlaywrightTimeout:
        log.warning("Greenhouse didn't confirm the resume upload")
        session.need_human("Resume/CV")


async def fill(session: FormSession) -> None:
    page, profile = session.page, session.profile
    form = page.locator("#application-form")
    try:
        await form.wait_for(state="visible", timeout=20000)
    except PlaywrightTimeout as exc:
        raise FormUnavailable("No application form on the page; the posting has probably closed.") from exc
    await page.wait_for_timeout(1500)  # let React attach its handlers, or typed values get wiped

    await _attach_resume(session)

    location = profile.get("location") or {}
    for item in await form.evaluate(_COLLECT_JS):
        element_id, label, required = item["id"], item["label"], item["required"]
        field = _by_id(session, element_id)

        if element_id == "country" and (country := location.get("country")):  # phone dialling code
            await _select(session, element_id, label, country, rf"^\s*{re.escape(country)}\s*\+", required=required)
        elif element_id == "phone":
            digits = re.sub(r"\D", "", session.contact.get("phone") or "")
            national = digits[1:] if len(digits) == 11 and digits.startswith("1") else digits
            await session.fill_text(field, label, national, required=required)
        elif element_id == "candidate-location" and (city := location.get("city")):
            # The lookup wants the bare city; the state keeps Charlotte, NC apart from Charlotte, MI.
            state = location.get("state_name") or location.get("state") or ""
            await _select(session, element_id, label, city,
                          rf"^\s*{re.escape(city)}, {re.escape(state)}\b", required=required)
        elif item["kind"] == "select":
            if answer := choice_answer(label, profile):
                await _select(session, element_id, label, answer, rf"^\s*{answer}\b", required=required)
            else:
                session.need_human(label, required)
        elif item["kind"] == "check":
            session.need_human(label, required)
        elif value := profile_text(label, profile):
            await session.fill_text(field, label, value, required=required)
        elif element_id.startswith("question_"):
            session.queue_open_question(label, field, required)
        else:
            session.need_human(label, required)

    await session.answer_open_questions()
