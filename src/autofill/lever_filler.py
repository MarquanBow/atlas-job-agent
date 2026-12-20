"""Fills Lever application forms (jobs.lever.co/<site>/<id>/apply)."""

from __future__ import annotations

import logging
import re

from playwright.async_api import Locator
from playwright.async_api import TimeoutError as PlaywrightTimeout

from .answers import choice_answer, profile_text
from .form import FormSession, FormUnavailable, clean_label
from .guard import click_option

log = logging.getLogger(__name__)

# Tags each question with data-atlas-q so it can be located again.
_COLLECT_JS = r"""
form => [...form.querySelectorAll('.application-question')].filter(q => q.getClientRects().length).map((q, i) => {
    q.setAttribute('data-atlas-q', i);
    const controls = [...q.querySelectorAll('input, textarea, select')].filter(c => c.type !== 'hidden');
    const c = controls.find(c => c.type !== 'file') || controls[0];
    if (!c) return null;
    const label = q.querySelector('.application-label')?.innerText || c.labels?.[0]?.innerText || '';
    return {
      index: i, name: c.name, label, required: c.required || /✱/.test(label),
      kind: c.type === 'file' ? 'file' : c.tagName === 'SELECT' ? 'select'
          : (c.type === 'radio' || c.type === 'checkbox') ? 'check' : 'text',
    };
  }).filter(Boolean)
"""


async def _attach_resume(session: FormSession) -> None:
    payload = session.resume_payload()
    if payload is None:
        session.need_human("Resume/CV")
        return
    await session.page.locator("#resume-upload-input").set_input_files(payload)
    try:
        await session.page.locator(".resume-upload-success").first.wait_for(state="visible", timeout=30000)
        session.report.resume_attached = True
    except PlaywrightTimeout:
        log.warning("Lever didn't confirm the resume upload")
        session.need_human("Resume/CV")


async def _fill_location(session: FormSession, field: Locator, label: str, required: bool) -> None:
    location = session.profile.get("location") or {}
    city = location.get("city")
    if not city:
        session.need_human(label, required)
        return
    await field.fill("")
    await field.press_sequentially(location.get("display") or city, delay=40)
    option = session.page.locator(".dropdown-results > div").filter(
        has_text=re.compile(rf"^\s*{re.escape(city)}\b", re.IGNORECASE)
    ).first
    try:
        await option.wait_for(state="visible", timeout=8000)
        text = clean_label(await option.inner_text())
        await click_option(option)
        session.report.filled.append((clean_label(label), text))
    except PlaywrightTimeout:
        log.info("Lever offered no location suggestion for %s", city)
        session.need_human(label, required)


async def _choose(session: FormSession, question: Locator, kind: str, label: str, answer: str, required: bool) -> None:
    try:
        if kind == "select":
            await question.locator("select").select_option(label=answer, timeout=5000)
        else:
            await question.get_by_label(answer, exact=True).check(timeout=5000)
        session.report.filled.append((clean_label(label), answer))
    except Exception as exc:
        log.info("Couldn't choose %r for %r: %s", answer, clean_label(label)[:60], str(exc).splitlines()[0])
        session.need_human(label, required)


async def fill(session: FormSession) -> None:
    page, profile = session.page, session.profile
    form = page.locator("#application-form")
    try:
        await form.wait_for(state="visible", timeout=20000)
    except PlaywrightTimeout as exc:
        raise FormUnavailable("No application form on the page; the posting has probably closed.") from exc

    # First, because Lever parses the resume and overwrites the contact fields.
    await _attach_resume(session)

    direct = {"name": profile.get("name"), "email": session.contact.get("email"), "phone": session.contact.get("phone")}
    for item in await form.evaluate(_COLLECT_JS):
        name, label, kind, required = item["name"], item["label"], item["kind"], item["required"]
        question = page.locator(f'[data-atlas-q="{item["index"]}"]')
        if kind == "file":
            if name != "resume":
                session.need_human(label, required)
            continue
        if kind in ("select", "check"):
            answer = None if name.startswith("eeo") else choice_answer(label, profile)
            if answer:
                await _choose(session, question, kind, label, answer, required)
            else:
                session.need_human(label, required)
            continue

        field = question.locator("textarea, input:not([type=hidden]):not([type=file])").first
        if name in direct:
            await session.fill_text(field, label, direct[name], required=required)
        elif name == "location":
            await _fill_location(session, field, label, required)
        elif value := profile_text(label, profile):
            await session.fill_text(field, label, value, required=required)
        elif name.startswith("cards["):
            session.queue_open_question(label, field, required)
        else:
            session.need_human(label, required)

    await session.answer_open_questions()
