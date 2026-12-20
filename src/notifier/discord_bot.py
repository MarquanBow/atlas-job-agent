"""Always-on Discord bot: handles the job-card buttons.

    python -m src.notifier.discord_bot

Buttons are `DynamicItem`s matched by custom_id (`atlas:<action>:<job uuid>`), so
they keep working after restarts and on cards posted by the cron's REST notifier.
Each press runs `status.transition()` (DB + Sheet) and re-renders the card.
"""

from __future__ import annotations

import asyncio
import logging
import re
import sys
from collections.abc import Awaitable, Callable

import discord

from src import db
from src.config import ConfigError, Settings, configure_logging
from src.db import Job, JobStatus
from src.status import InvalidTransition, JobNotFound, transition

from . import JobDigestItem
from .discord_ui import ACTIONS, CUSTOM_ID_RE, ENABLED_ACTIONS, build_embed, custom_id

log = logging.getLogger("atlas.bot")

# Phase 3 plugs the Playwright runner in here: (bot, interaction, job) -> None
AutofillHandler = Callable[["AtlasBot", discord.Interaction, Job], Awaitable[None]]


class JobActionButton(discord.ui.DynamicItem[discord.ui.Button], template=re.compile(CUSTOM_ID_RE.pattern)):
    def __init__(self, action: str, job_id: str, *, disabled: bool = False):
        spec = ACTIONS[action]
        super().__init__(
            discord.ui.Button(
                label=spec.label,
                style=discord.ButtonStyle(spec.style),
                custom_id=custom_id(action, job_id),
                disabled=disabled,
            )
        )
        self.action = action
        self.job_id = job_id

    @classmethod
    async def from_custom_id(
        cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match[str]
    ) -> JobActionButton:
        return cls(match["action"], match["job_id"])

    async def callback(self, interaction: discord.Interaction) -> None:  # type: ignore[override]
        bot = interaction.client
        assert isinstance(bot, AtlasBot)
        await bot.handle_action(interaction, self.action, self.job_id)


def build_view(item: JobDigestItem, status: JobStatus) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    enabled = ENABLED_ACTIONS.get(status, set())
    for spec in ACTIONS.values():
        view.add_item(JobActionButton(spec.action, str(item.job_id), disabled=spec.action not in enabled))
    view.add_item(discord.ui.Button(style=discord.ButtonStyle.link, label="Open listing", url=item.url))
    return view


async def placeholder_autofill(bot: AtlasBot, interaction: discord.Interaction, job: Job) -> None:
    await interaction.followup.send(
        "⚙️ Marked **PREPPING**. Playwright autofill lands in Phase 3; for now, open the listing, "
        "apply yourself, then press **Mark Submitted**.",
        ephemeral=True,
    )


class AtlasBot(discord.Client):
    def __init__(self, settings: Settings, autofill_handler: AutofillHandler = placeholder_autofill):
        intents = discord.Intents.none()
        intents.guilds = True  # needed for guild.owner_id (default authorization)
        super().__init__(intents=intents)
        self.settings = settings
        self.autofill_handler = autofill_handler

    async def setup_hook(self) -> None:
        self.add_dynamic_items(JobActionButton)

    async def on_ready(self) -> None:
        log.info("Logged in as %s (id %s)", self.user, self.user and self.user.id)
        channel = self.get_channel(self.settings.discord_channel_id or 0)
        if channel is None:
            log.error("Can't see DISCORD_CHANNEL_ID=%s; check the bot's channel permissions",
                      self.settings.discord_channel_id)
        else:
            log.info("Watching #%s", getattr(channel, "name", channel))
        if not self.settings.discord_allowed_user_ids:
            log.warning("DISCORD_ALLOWED_USER_IDS is empty: only the server owner can press job buttons")

    def is_authorized(self, interaction: discord.Interaction) -> bool:
        allowed = self.settings.discord_allowed_user_ids
        if allowed:
            return interaction.user.id in allowed
        return interaction.guild is not None and interaction.user.id == interaction.guild.owner_id

    async def render(self, interaction: discord.Interaction, job: Job) -> None:
        """Re-draw the card the button belongs to for the job's current status."""
        item = JobDigestItem.from_job(job)
        status = JobStatus(job.status)
        await interaction.edit_original_response(
            embed=discord.Embed.from_dict(build_embed(item, status)), view=build_view(item, status)
        )

    async def handle_action(self, interaction: discord.Interaction, action: str, job_id: str) -> None:
        if not self.is_authorized(interaction):
            await interaction.response.send_message("These buttons are reserved for the job seeker.", ephemeral=True)
            log.warning("Unauthorized click by %s (%s) on %s", interaction.user, interaction.user.id, job_id)
            return

        # Acknowledge within Discord's 3s window; the DB/Sheet work may take longer.
        await interaction.response.defer()
        spec = ACTIONS[action]
        try:
            job = await asyncio.to_thread(transition, self.settings, job_id, spec.target)
        except JobNotFound:
            await interaction.followup.send("That job isn't in the database anymore.", ephemeral=True)
            return
        except InvalidTransition as exc:
            current = await asyncio.to_thread(db.get_job, job_id)
            if current:
                await self.render(interaction, current)  # card may be stale; show the truth
            await interaction.followup.send(f"Can't do that: job is already **{exc.current}**.", ephemeral=True)
            return
        except Exception:
            log.exception("Action %s failed for job %s", action, job_id)
            await interaction.followup.send("Something went wrong; check the bot logs.", ephemeral=True)
            return

        await self.render(interaction, job)
        log.info("%s pressed %s on %s @ %s", interaction.user, action, job.title, job.company)
        if action == "prep":
            try:
                await self.autofill_handler(self, interaction, job)
            except Exception:
                log.exception("Autofill handler failed for %s", job_id)
                await asyncio.to_thread(transition, self.settings, job_id, JobStatus.SENT,
                                        autofill_error="autofill handler crashed")
                await interaction.followup.send("Autofill failed; the job is back to awaiting your decision.",
                                                ephemeral=True)


def main() -> int:
    settings = Settings.from_env()
    configure_logging(settings.log_level)
    try:
        settings.validate("db", "discord")
    except ConfigError as exc:
        log.error("Configuration error: %s", exc)
        return 1
    db.init_db(settings.database_url)  # type: ignore[arg-type]
    bot = AtlasBot(settings)
    bot.run(settings.discord_bot_token, log_handler=None)  # type: ignore[arg-type]
    return 0


if __name__ == "__main__":
    sys.exit(main())
