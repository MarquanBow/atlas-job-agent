"""Always-on Discord bot: handles the job-card buttons.

    python -m src.notifier.discord_bot

Buttons are `DynamicItem`s matched by custom_id (`atlas:<action>:<job uuid>`), so
they keep working after restarts and on cards posted by the cron's REST notifier.
Each press runs `status.transition()` (DB + Sheet) and re-renders the card.
"Prep Application" also runs the autofiller, which stops before submit; the
screenshot and drafts go to the channel, or by DM if the whole server can read it.
"""

from __future__ import annotations

import asyncio
import io
import logging
import re
import sys
from typing import Any

import discord

from src import db
from src.autofill.form import FormUnavailable
from src.autofill.playwright_runner import AutofillResult, AutofillRunner, UnsupportedSource
from src.config import ConfigError, Settings, configure_logging
from src.db import Job, JobStatus
from src.status import InvalidTransition, JobNotFound, transition

from . import JobDigestItem
from .discord_ui import ACTIONS, CUSTOM_ID_RE, ENABLED_ACTIONS, build_autofill_embed, build_drafts_text, build_embed, custom_id

log = logging.getLogger("atlas.bot")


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


class AtlasBot(discord.Client):
    def __init__(self, settings: Settings):
        intents = discord.Intents.none()
        intents.guilds = True  # needed for guild.owner_id (default authorization)
        super().__init__(intents=intents)
        self.settings = settings
        self.autofill = AutofillRunner(settings)
        self._recovered = False

    async def setup_hook(self) -> None:
        self.add_dynamic_items(JobActionButton)

    async def close(self) -> None:
        await self.autofill.close()
        await super().close()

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
        if not self._recovered:  # on_ready also fires on reconnects, when an autofill may be running
            self._recovered = True
            await self._recover_stuck_jobs()

    async def _recover_stuck_jobs(self) -> None:
        for job in await asyncio.to_thread(db.get_stuck_prepping):
            log.info("Resetting %s @ %s, interrupted by a restart", job.title, job.company)
            job = await asyncio.to_thread(transition, self.settings, job.id, JobStatus.SENT,
                                          autofill_error="interrupted by a bot restart")
            await self.render_card(job)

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

    async def render_card(self, job: Job) -> None:
        """Re-draw a job's card without an interaction (those expire after 15 minutes)."""
        channel = self.get_channel(self.settings.discord_channel_id or 0)
        if not isinstance(channel, discord.TextChannel) or not job.discord_message_id:
            return
        item, status = JobDigestItem.from_job(job), JobStatus(job.status)
        try:
            await channel.get_partial_message(job.discord_message_id).edit(
                embed=discord.Embed.from_dict(build_embed(item, status)), view=build_view(item, status)
            )
        except discord.HTTPException:
            log.exception("Couldn't update the card for job %s", job.id)

    async def run_autofill(self, interaction: discord.Interaction, job: Job) -> None:
        """Fill the application, stop before submit, and report back. Never leaves a job in PREPPING."""
        await interaction.followup.send(
            "⚙️ Filling in the application. I'll stop before submit and send you a screenshot.", ephemeral=True
        )
        job_view = {
            "id": job.id, "source": job.source, "company_key": job.company_key, "external_id": job.external_id,
            "apply_url": job.apply_url, "company": job.company, "title": job.title, "description": job.description,
        }
        error: str | None = None
        result: AutofillResult | None = None
        try:
            result = await self.autofill.run(job_view)
        except (UnsupportedSource, FormUnavailable) as exc:
            error = str(exc)
        except TimeoutError:
            error = "The form took too long to fill."
        except Exception as exc:
            log.exception("Autofill failed for %s", job.id)
            error = f"Autofill hit an error ({type(exc).__name__}); details are in the bot logs."

        try:
            if result is None:
                updated = await asyncio.to_thread(transition, self.settings, job.id, JobStatus.SENT, autofill_error=error)
            else:
                updated = await asyncio.to_thread(
                    transition, self.settings, job.id, JobStatus.AWAITING_SUBMIT,
                    autofill_screenshot_path=str(result.screenshot_path), autofill_error=None,
                )
        except InvalidTransition as exc:
            log.info("Job %s became %s during autofill; dropping the result", job.id, exc.current)
            await self.autofill.close_window(str(job.id))
            return
        await self.render_card(updated)

        if result is None:
            await self._send_private(interaction, content=f"⚠️ **{job.title} @ {job.company}**: {error}\n"
                                                          f"You can still apply yourself: {job.apply_url or job.url}")
            return
        files = [discord.File(result.screenshot_path, filename="application.jpg")]
        if drafts := build_drafts_text(result.report.drafts):
            files.append(discord.File(io.BytesIO(drafts.encode("utf-8")), filename="drafted_answers.txt"))
        embed = build_autofill_embed(
            job.title, job.company, result.form_url, result.report, window_open=result.window_open
        )
        await self._send_private(interaction, embed=discord.Embed.from_dict(embed), files=files)

    async def _send_private(self, interaction: discord.Interaction, **message: Any) -> None:
        """Screenshots show your phone number and email, so never post them where the whole server can look."""
        channel = self.get_channel(self.settings.discord_channel_id or 0)
        if isinstance(channel, discord.TextChannel) and not channel.permissions_for(channel.guild.default_role).view_channel:
            await channel.send(**message)
            return
        try:
            await interaction.user.send(**message)
        except discord.Forbidden:  # DMs closed
            log.warning("Can't DM %s; sending an ephemeral reply instead", interaction.user)
            for file in message.get("files", []):
                file.reset()
            await interaction.followup.send(ephemeral=True, **message)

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
            await self.run_autofill(interaction, job)
        else:
            await self.autofill.close_window(job_id)  # skipped or submitted: done with the form


def main() -> int:
    settings = Settings.from_env()
    configure_logging(settings.log_level)
    try:
        settings.validate("db", "discord")
    except ConfigError as exc:
        log.error("Configuration error: %s", exc)
        return 1
    db.init_db(settings.database_url)  # type: ignore[arg-type]
    try:
        bot = AtlasBot(settings)
    except ConfigError as exc:
        log.error("Configuration error: %s", exc)
        return 1
    bot.run(settings.discord_bot_token, log_handler=None)  # type: ignore[arg-type]
    return 0


if __name__ == "__main__":
    sys.exit(main())
