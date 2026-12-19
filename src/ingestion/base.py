"""Shared ingestion primitives: the normalized posting model, HTTP + HTML helpers."""

from __future__ import annotations

import hashlib
import html
import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from html.parser import HTMLParser
from typing import Any

import httpx
from tenacity import (
    before_sleep_log,
    retry,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential_jitter,
)

log = logging.getLogger(__name__)

USER_AGENT = "ATLAS-JobAgent/0.1 (+personal job search; contact via GitHub)"


class BoardNotFound(Exception):
    """The ATS board token doesn't exist (HTTP 404) — a config problem, not transient."""


@dataclass(slots=True)
class JobPosting:
    source: str  # greenhouse | lever | adzuna
    company_key: str  # board token (or "adzuna")
    company: str
    external_id: str
    title: str
    url: str
    posted_at: datetime  # UTC-aware
    description: str
    location: str | None = None
    workplace_type: str | None = None  # remote | hybrid | onsite | None
    apply_url: str | None = None

    @property
    def fingerprint(self) -> str:
        norm = lambda s: re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()  # noqa: E731
        raw = "|".join((norm(self.company), norm(self.title), norm(self.location)))
        return hashlib.sha256(raw.encode()).hexdigest()


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------


def _is_retryable(exc: BaseException) -> bool:
    if isinstance(exc, httpx.TransportError):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code == 429 or exc.response.status_code >= 500
    return False


def build_client(timeout: float) -> httpx.Client:
    return httpx.Client(
        timeout=httpx.Timeout(timeout),
        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
        follow_redirects=True,
    )


def fetch_json(client: httpx.Client, url: str, *, params: dict[str, Any] | None = None, retries: int = 3) -> Any:
    """GET JSON with exponential-backoff retries on 429/5xx/network errors."""

    @retry(
        reraise=True,
        stop=stop_after_attempt(max(1, retries)),
        wait=wait_exponential_jitter(initial=1, max=20),
        retry=retry_if_exception(_is_retryable),
        before_sleep=before_sleep_log(log, logging.WARNING),
    )
    def _get() -> Any:
        resp = client.get(url, params=params)
        if resp.status_code == 404:
            raise BoardNotFound(url)
        resp.raise_for_status()
        return resp.json()

    return _get()


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------


class _TextExtractor(HTMLParser):
    _BLOCK = {"p", "div", "br", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "section"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag == "li":
            self.parts.append("\n- ")
        elif tag in self._BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._BLOCK:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def html_to_text(raw: str | None, *, unescape_first: bool = False) -> str:
    """Convert (optionally entity-encoded) HTML into readable plain text."""
    if not raw:
        return ""
    if unescape_first:
        raw = html.unescape(raw)
    parser = _TextExtractor()
    parser.feed(raw)
    parser.close()
    text = "".join(parser.parts).replace("\xa0", " ")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n\n", text)
    return text.strip()


def parse_iso_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def parse_epoch_ms(value: Any) -> datetime | None:
    try:
        return datetime.fromtimestamp(int(value) / 1000, tz=UTC)
    except (TypeError, ValueError, OverflowError):
        return None
