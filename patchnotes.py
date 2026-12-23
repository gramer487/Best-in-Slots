"""Warframe PC patch-note alerts: polls the official patch-notes index JSON."""

from __future__ import annotations

import asyncio
import datetime as dt

import aiohttp
import discord

import warframe_forums
from config import config, save
from permissions import AdminOnlyView
from suggestions import sync_weapons

INDEX_URL = "https://www.warframe.com/en/patch-notes/pc/json?page=1"
SITE_URL = "https://www.warframe.com/en"
HEADERS = {
    "User-Agent": "BestInSlotsBot/1.0 (+https://discord.gg/bestinslots)",
    "X-Requested-With": "XMLHttpRequest",
}

_check_lock = asyncio.Lock()
_tasks: set[asyncio.Task] = set()


def flatten_notes(data: dict) -> list[dict]:
    """Newest-first list of every note on the index, with its update's main image."""
    notes = []
    for group in data.get("groupedNotes") or []:
        main = group.get("main") or {}
        entries = list(group.get("notes") or [])
        main_link = main.get("page_link")
        # Major updates are usually the last entry of their group; add them if missing.
        if main_link and not any(entry.get("page_link") == main_link for entry in entries):
            entries.append({"title": main.get("title"), "page_link": main_link})
        for entry in entries:
            link = entry.get("page_link")
            title = entry.get("title")
            if not link or not title:
                continue
            url = link if link.startswith("http") else f"{SITE_URL}/{link.lstrip('/')}"
            notes.append(
                {
                    "link": link,
                    "title": title,
                    "url": url,
                    "image": main.get("image"),
                }
            )
    return notes


async def fetch_notes(session: aiohttp.ClientSession) -> list[dict]:
    """Every note currently listed on the first index page, newest first."""
    async with session.get(INDEX_URL, headers=HEADERS) as resp:
        resp.raise_for_status()
        data = await resp.json(content_type=None)
    return flatten_notes(data)


def build_embed(note: dict) -> discord.Embed:
    """The patch-note embed: Warframe author, linked note title, update art, caught time."""
    note_title = note["title"].replace("[", r"\[").replace("]", r"\]")
    embed = discord.Embed(
        description=f"[{note_title}]({note['url']})"[:4096],
        color=discord.Color.gold(),
        timestamp=dt.datetime.now(dt.timezone.utc),
    )
    embed.set_author(name="Warframe")
    if note.get("image"):
        embed.set_image(url=note["image"])
    return embed


async def _post(channel, note: dict, role: discord.Role | None) -> None:
    if role is not None:
        await channel.send(
            content=role.mention,
            embed=build_embed(note),
            allowed_mentions=discord.AllowedMentions(
                everyone=False, users=False, roles=[role], replied_user=False
            ),
        )
    else:
        await channel.send(
            embed=build_embed(note), allowed_mentions=discord.AllowedMentions.none()
        )


async def check(bot: discord.Client) -> None:
    """Post patch notes that weren't on the index the last time we looked."""
    if not config["patchnote_channel_id"]:
        return
    if _check_lock.locked():
        return
    async with _check_lock:
        channel = bot.get_channel(config["patchnote_channel_id"])
        if channel is None:
            return
        try:
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=15)
            ) as session:
                notes = await fetch_notes(session)
        except (aiohttp.ClientError, ValueError, TimeoutError) as e:
            print(f"Patch notes fetch failed: {e!r}")
            return
        if not notes:
            return
        guild = getattr(channel, "guild", None)
        role_id = config["patchnote_ping_role_id"]
        role = guild.get_role(role_id) if guild is not None and role_id else None
        seen = config["patchnotes_seen"]
        if not seen:
            # First check after setup: post only the newest note so the setup can be
            # verified, and mark the rest of the current list as seen.
            try:
                await _post(channel, notes[0], role)
            except discord.HTTPException as e:
                print(f"Patch note post failed: {e}")
                return
            config["patchnotes_seen"] = [note["link"] for note in notes]
            save()
            await sync_weapons()
            warframe_forums.schedule_sync(bot)
            return
        seen_set = set(seen)
        unseen = [note for note in notes if note["link"] not in seen_set]
        for note in reversed(unseen):  # oldest first, so the channel reads chronologically
            try:
                await _post(channel, note, role)
            except discord.HTTPException as e:
                print(f"Patch note post failed: {e}")
                return  # the failed note and everything after it is retried next tick
            seen.append(note["link"])
            save()
        if unseen:
            await sync_weapons()
            warframe_forums.schedule_sync(bot)


def check_soon(bot: discord.Client) -> None:
    """Run a check in the background (used right after setup is saved)."""
    task = asyncio.create_task(check(bot))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


class PatchNotesSetupView(AdminOnlyView):
    """Setup page: where Warframe patch notes post and which role is pinged."""

    def __init__(self, guild: discord.Guild):
        super().__init__(timeout=1800)
        self.guild = guild
        channel_default = (
            [guild.get_channel(config["patchnote_channel_id"])]
            if config["patchnote_channel_id"]
            and guild.get_channel(config["patchnote_channel_id"])
            else []
        )
        self.channel_select = discord.ui.ChannelSelect(
            placeholder="Channel that receives Warframe patch notes",
            channel_types=[discord.ChannelType.text, discord.ChannelType.news],
            min_values=1,
            max_values=1,
            row=0,
            default_values=channel_default,
        )
        role_default = (
            [guild.get_role(config["patchnote_ping_role_id"])]
            if config["patchnote_ping_role_id"]
            and guild.get_role(config["patchnote_ping_role_id"])
            else []
        )
        self.role_select = discord.ui.RoleSelect(
            placeholder="Role pinged for new patch notes",
            min_values=1,
            max_values=1,
            row=1,
            default_values=role_default,
        )
        for select in (self.channel_select, self.role_select):
            select.callback = self._ack
            self.add_item(select)
        for label, style, callback in (
            ("Save setup", discord.ButtonStyle.green, self._save),
            ("Clear ping role", discord.ButtonStyle.secondary, self._clear_ping),
            ("← Back", discord.ButtonStyle.grey, self._back),
        ):
            button = discord.ui.Button(label=label, style=style, row=2)
            button.callback = callback
            self.add_item(button)

    async def _ack(self, interaction: discord.Interaction) -> None:
        # Selects are read on Save — just acknowledge the pick.
        await interaction.response.defer()

    async def _save(self, interaction: discord.Interaction) -> None:
        channels = self.channel_select.values or self.channel_select.default_values
        roles = self.role_select.values or self.role_select.default_values
        if not channels:
            await interaction.response.send_message(
                "Pick a channel for patch notes first.", ephemeral=True
            )
            return
        channel = self.guild.get_channel(channels[0].id)
        role = self.guild.get_role(roles[0].id) if roles else None
        if channel is None or (roles and role is None):
            await interaction.response.send_message(
                "Something picked here no longer exists — pick it again.", ephemeral=True
            )
            return
        config["patchnote_channel_id"] = channel.id
        config["patchnote_ping_role_id"] = role.id if role is not None else None
        save()
        ping_text = f"New patch notes ping {role.name}." if role else "New patch notes ping no role."
        await interaction.response.edit_message(
            content=f"✅ Saved. Warframe patch notes post in {channel.mention}. {ping_text}",
            view=PatchNotesSetupView(self.guild),
        )
        check_soon(interaction.client)

    async def _clear_ping(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        config["patchnote_ping_role_id"] = None
        save()
        await interaction.edit_original_response(
            content="Cleared. New patch notes won't ping a role.",
            view=PatchNotesSetupView(self.guild),
        )

    async def _back(self, interaction: discord.Interaction) -> None:
        from views import SetupMenuView

        await interaction.response.edit_message(
            content="**Setup** — what do you want to configure?",
            view=SetupMenuView(self.guild),
        )
