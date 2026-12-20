"""State shared by the ATS-specific fillers: the page, the answers and the running report."""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from playwright.async_api import Locator, Page

from .answers import AnswerDrafter, is_human_only

log = logging.getLogger(__name__)


class FormUnavailable(RuntimeError):
    """The application form isn't there (posting closed, or the page layout changed)."""


@dataclass
class FillReport:
    filled: list[tuple[str, str]] = field(default_factory=list)
    drafts: list[tuple[str, str]] = field(default_factory=list)
    needs_you: list[str] = field(default_factory=list)  # required questions left blank
    resume_attached: bool = False


def clean_label(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[*✱]", "", text or "")).strip()


@dataclass
class FormSession:
    page: Page
    job: dict[str, Any]
    profile: dict[str, Any]
    resume_path: Path
    drafter: AnswerDrafter
    report: FillReport = field(default_factory=FillReport)
    _open_questions: list[tuple[str, Locator, bool]] = field(default_factory=list)

    @property
    def contact(self) -> dict[str, Any]:
        return self.profile.get("contact") or {}

    def need_human(self, label: str, required: bool = True) -> None:
        label = clean_label(label)[:200]
        if required and label and label not in self.report.needs_you:
            self.report.needs_you.append(label)

    async def _type(self, locator: Locator, label: str, value: str | None, required: bool) -> bool:
        """Type a value and read it back; anything that didn't stick goes to the human."""
        if value:
            try:
                await locator.fill(value, timeout=5000)
                if (await locator.input_value()).strip():
                    return True
                log.warning("%r was empty after filling", clean_label(label)[:60])
            except Exception as exc:
                log.warning("Couldn't fill %r: %s", clean_label(label)[:60], str(exc).splitlines()[0])
        self.need_human(label, required)
        return False

    async def fill_text(self, locator: Locator, label: str, value: str | None, *, required: bool = True) -> None:
        if await self._type(locator, label, value, required):
            self.report.filled.append((clean_label(label), value or ""))

    def resume_payload(self) -> dict[str, Any] | None:
        """The resume under a clean filename, since recruiters see it."""
        if not self.resume_path.exists():
            return None
        name = re.sub(r"[^A-Za-z0-9]+", "_", self.profile["name"]).strip("_")
        return {
            "name": f"{name}_Resume.pdf",
            "mimeType": "application/pdf",
            "buffer": self.resume_path.read_bytes(),
        }

    def queue_open_question(self, label: str, locator: Locator, required: bool) -> None:
        """Draft later (all questions go to the LLM in one call), unless it's human-only."""
        if is_human_only(label):
            self.need_human(label, required)
        else:
            self._open_questions.append((label, locator, required))

    async def answer_open_questions(self) -> None:
        if not self._open_questions:
            return
        labels = [clean_label(label) for label, _, _ in self._open_questions]
        drafts = await asyncio.to_thread(self.drafter.draft, self.job, labels)
        for i, (label, locator, required) in enumerate(self._open_questions):
            if await self._type(locator, label, drafts.get(i), required):
                self.report.drafts.append((labels[i], drafts[i]))
