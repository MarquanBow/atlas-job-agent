"""Discord digest delivery over the REST API (used by the daily cron).

The cron process doesn't hold a gateway connection; it just POSTs messages whose
buttons carry `atlas:<action>:<job uuid>` custom_ids. The always-on bot
(`discord_bot.py`) handles the clicks, even on messages it didn't send.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Sequence
from typing import Any

import httpx

from src.config import Settings
from src.db import JobStatus

from . import JobDigestItem, Notifier
from .discord_ui import build_components, build_digest_header, build_embed

log = logging.getLogger(__name__)

API_BASE = "https://discord.com/api/v10"
MAX_RETRIES = 4


class DiscordNotifier(Notifier):
    def __init__(self, settings: Settings, *, max_jobs: int = 20):
        settings.validate("discord")
        self._token = settings.discord_bot_token
        self._channel_id = settings.discord_channel_id
        self._timeout = settings.http_timeout_seconds
        self._max_jobs = max_jobs

    def _post(self, client: httpx.Client, payload: dict[str, Any]) -> dict[str, Any]:
        """POST a message, honoring Discord's 429 retry_after."""
        url = f"/channels/{self._channel_id}/messages"
        for attempt in range(1, MAX_RETRIES + 1):
            resp = client.post(url, json=payload)
            if resp.status_code == 429:
                retry_after = float(resp.json().get("retry_after", 1.0))
                log.warning("Discord rate limited; retrying in %.1fs", retry_after)
                time.sleep(retry_after + 0.25)
                continue
            if resp.status_code >= 500 and attempt < MAX_RETRIES:
                time.sleep(2**attempt)
                continue
            if resp.status_code in (401, 403, 404):
                raise RuntimeError(
                    f"Discord {resp.status_code}: check DISCORD_BOT_TOKEN, DISCORD_CHANNEL_ID and the bot's "
                    f"channel permissions ({resp.text[:200]})"
                )
            resp.raise_for_status()
            return resp.json()
        raise RuntimeError("Discord: gave up after repeated rate limits/server errors")

    def send_digest(self, items: Sequence[JobDigestItem]) -> dict[uuid.UUID, int | None]:
        if not items:
            log.info("Discord: no new matches; nothing posted")
            return {}
        ranked = sorted(items, key=lambda i: i.score or 0, reverse=True)
        batch = ranked[: self._max_jobs]
        delivered: dict[uuid.UUID, int | None] = {}
        headers = {"Authorization": f"Bot {self._token}", "User-Agent": "ATLAS-JobAgent (job digest, 0.1)"}
        with httpx.Client(base_url=API_BASE, headers=headers, timeout=self._timeout) as client:
            self._post(client, build_digest_header(len(batch), len(items)))
            for item in batch:
                try:
                    # Cards are rendered as SENT: that's the status they'll have once delivered.
                    msg = self._post(
                        client,
                        {
                            "embeds": [build_embed(item, JobStatus.SENT)],
                            "components": build_components(item, JobStatus.SENT),
                        },
                    )
                    delivered[item.job_id] = int(msg["id"])
                except Exception:
                    # One bad card must not lose the rest; it stays NEW and is re-sent next run.
                    log.exception("Discord: failed to post job %s", item.job_id)
        log.info("Discord: posted %d/%d job card(s)", len(delivered), len(batch))
        return delivered
