"""Discord message layout as plain JSON-able dicts.

Used by both the cron's REST notifier (posts digests) and the always-on bot (edits
messages after a button press), so a job card looks identical either way. Nothing
here imports discord.py.

Button custom_ids encode the DB job UUID — `atlas:<action>:<uuid>` — which is what
lets the bot handle clicks on messages posted by another process or before a restart.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from src.db import JobStatus

from . import JobDigestItem

if TYPE_CHECKING:
    from src.autofill.form import FillReport

CUSTOM_ID_PREFIX = "atlas"
CUSTOM_ID_RE = re.compile(r"atlas:(?P<action>prep|skip|submit):(?P<job_id>[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})")

# Discord component constants
ACTION_ROW, BUTTON = 1, 2
PRIMARY, SECONDARY, SUCCESS, DANGER, LINK = 1, 2, 3, 4, 5


@dataclass(frozen=True)
class ActionSpec:
    action: str
    label: str
    style: int
    target: JobStatus


ACTIONS: dict[str, ActionSpec] = {
    "prep": ActionSpec("prep", "Prep Application", PRIMARY, JobStatus.PREPPING),
    "skip": ActionSpec("skip", "Skip", SECONDARY, JobStatus.SKIPPED),
    "submit": ActionSpec("submit", "Mark Submitted", SUCCESS, JobStatus.SUBMITTED),
}

# Which actions are clickable in each status (others render disabled).
ENABLED_ACTIONS: dict[JobStatus, set[str]] = {
    JobStatus.NEW: {"prep", "skip", "submit"},
    JobStatus.SENT: {"prep", "skip", "submit"},
    JobStatus.PREPPING: {"skip", "submit"},
    JobStatus.AWAITING_SUBMIT: {"prep", "skip", "submit"},  # prep = re-run autofill
    JobStatus.SKIPPED: {"prep", "submit"},
    JobStatus.SUBMITTED: set(),
}

STATUS_DISPLAY: dict[JobStatus, tuple[str, int]] = {
    JobStatus.NEW: ("🆕 New", 0x5865F2),
    JobStatus.SENT: ("📬 Awaiting your decision", 0x5865F2),
    JobStatus.PREPPING: ("⚙️ Prepping application…", 0xF1C40F),
    JobStatus.AWAITING_SUBMIT: ("📝 Ready for you to review & submit", 0xE67E22),
    JobStatus.SKIPPED: ("⏭️ Skipped", 0x95A5A6),
    JobStatus.SUBMITTED: ("✅ Submitted", 0x2ECC71),
}


def custom_id(action: str, job_id: uuid.UUID | str) -> str:
    return f"{CUSTOM_ID_PREFIX}:{action}:{job_id}"


def parse_custom_id(value: str) -> tuple[str, str] | None:
    m = CUSTOM_ID_RE.fullmatch(value)
    return (m["action"], m["job_id"]) if m else None


def _score_color(score: int | None) -> int:
    if score is None:
        return 0x5865F2
    return 0x2ECC71 if score >= 85 else 0x3498DB if score >= 75 else 0xF1C40F


def _truncate(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def build_embed(item: JobDigestItem, status: JobStatus) -> dict[str, Any]:
    status_label, status_color = STATUS_DISPLAY.get(status, (str(status), 0x5865F2))
    color = _score_color(item.score) if status in (JobStatus.NEW, JobStatus.SENT) else status_color

    score_lines = [f"**{item.score if item.score is not None else '—'}** / 100"]
    detail = []
    if item.llm_score is not None:
        detail.append(f"LLM {item.llm_score}")
    if item.skill_match:
        detail.append(item.skill_match)
    if detail:
        score_lines.append(" · ".join(detail))

    where = " · ".join(filter(None, [item.location, item.workplace_type]))
    fields: list[dict[str, Any]] = [
        {"name": "Fit", "value": "\n".join(score_lines), "inline": True},
        {"name": "Location", "value": _truncate(where or "Not specified", 200), "inline": True},
        {"name": "Posted", "value": f"<t:{int(item.posted_at.timestamp())}:R>", "inline": True},
    ]
    if item.matched_skills:
        fields.append({"name": "✅ You have", "value": _truncate(", ".join(item.matched_skills), 1000), "inline": False})
    if item.missing_skills:
        fields.append({"name": "⚠️ Gaps", "value": _truncate(", ".join(item.missing_skills), 1000), "inline": False})
    fields.append({"name": "Status", "value": status_label, "inline": False})

    return {
        "title": _truncate(item.title, 256),
        "url": item.url,
        "author": {"name": _truncate(item.company, 256)},
        "description": _truncate(item.summary or "", 1000),
        "color": color,
        "fields": fields,
        "footer": {"text": f"{item.source} · job {item.job_id}"},
        "timestamp": datetime.now(UTC).isoformat(),
    }


def build_components(item: JobDigestItem, status: JobStatus) -> list[dict[str, Any]]:
    enabled = ENABLED_ACTIONS.get(status, set())
    buttons: list[dict[str, Any]] = [
        {
            "type": BUTTON,
            "style": spec.style,
            "label": spec.label,
            "custom_id": custom_id(spec.action, item.job_id),
            "disabled": spec.action not in enabled,
        }
        for spec in ACTIONS.values()
    ]
    buttons.append({"type": BUTTON, "style": LINK, "label": "Open listing", "url": item.url})
    return [{"type": ACTION_ROW, "components": buttons}]


def build_digest_header(count: int, total_matches: int, since: datetime | None = None) -> dict[str, Any]:
    window = f"Jobs posted since <t:{int(since.timestamp())}:f>. " if since else ""
    if total_matches == 0:
        return {"content": f"## ☀️ A.T.L.A.S. daily digest — no new matches today\n{window}I'll check again tomorrow."}
    more = f" (showing top {count} of {total_matches})" if total_matches > count else ""
    plural = "es" if total_matches != 1 else ""
    return {
        "content": f"## 🎯 A.T.L.A.S. daily digest — {total_matches} new match{plural}{more}\n"
        f"{window}Use the buttons on each card. Nothing is ever submitted without you."
    }


def build_autofill_embed(
    title: str, company: str, form_url: str, report: FillReport, *, window_open: bool
) -> dict[str, Any]:
    if window_open:
        next_step = "The filled form is open in a browser window on your PC. Finish it and submit it there."
    else:
        next_step = (
            f"**[Open the application form]({form_url})** and use the screenshot to fill it in. "
            "The form I filled was in a background browser, so it doesn't carry over."
        )
    fields: list[dict[str, Any]] = []
    if report.needs_you:
        lines = "\n".join(f"• {_truncate(q, 120)}" for q in report.needs_you)
        fields.append({"name": f"✋ Needs you ({len(report.needs_you)})", "value": _truncate(lines, 1000), "inline": False})
    if report.drafts:
        lines = "\n".join(f"• {_truncate(q, 120)}" for q, _ in report.drafts)
        fields.append({"name": f"✏️ Drafted, check the wording ({len(report.drafts)})",
                       "value": _truncate(lines, 1000), "inline": False})
    resume = "attached" if report.resume_attached else "**not attached**"
    fields.append({"name": "Filled in", "value": f"{len(report.filled)} fields · resume {resume}", "inline": False})
    return {
        "title": _truncate(f"{title} @ {company}", 256),
        "url": form_url,
        "description": f"Not submitted. {next_step}\nThen press **Mark Submitted** on the job card.",
        "color": STATUS_DISPLAY[JobStatus.AWAITING_SUBMIT][1],
        "fields": fields,
        "image": {"url": "attachment://application.jpg"},
    }


def build_drafts_text(drafts: list[tuple[str, str]]) -> str:
    """Drafted answers as copy-pasteable text."""
    return "\n\n".join(f"Q: {question}\n\n{answer}" for question, answer in drafts)
