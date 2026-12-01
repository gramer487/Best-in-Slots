"""Raw-JSON message utility: /embed create and /embed edit."""

from __future__ import annotations

import json
import re

import discord
from discord import app_commands

import permissions

MESSAGE_LINK_RE = re.compile(
    r"<?https?://(?:www\.|ptb\.|canary\.)?discord(?:app)?\.com"
    r"/channels/(\d+)/(\d+)/(\d+)/?>?"
)


def _build_embed(data: dict, label: str) -> discord.Embed:
    """Build one embed, refusing whole message payloads pasted in an embed slot."""
    if "content" in data or "embeds" in data:
        raise ValueError(
            f"{label} must be a single embed object, not a whole message payload."
        )
    try:
        # `Embed.from_dict` raises on nulls like "color": null, so drop them and
        # let the embed fall back to its defaults instead.
        return discord.Embed.from_dict(
            {key: value for key, value in data.items() if value is not None}
        )
    except (TypeError, ValueError) as e:
        raise ValueError(f"{label} is invalid: {e}") from e


def _extra_embeds(
    embed_2: str | None, embed_3: str | None
) -> tuple[tuple[str, str], ...]:
    """The optional 2nd and 3rd embed options, labelled for error messages."""
    return tuple(
        (label, raw)
        for label, raw in (("The 2nd embed", embed_2), ("The 3rd embed", embed_3))
        if raw
    )


def _parse_payload(
    raw: str, extras: tuple[tuple[str, str], ...] = ()
) -> tuple[str | None, list[discord.Embed]]:
    """Turn the JSON message payload into arguments for send()/edit()."""
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        raise ValueError(f"Invalid JSON: {e}") from e
    if not isinstance(data, dict):
        raise ValueError("The JSON must be an object with `content` and/or `embeds`.")
    content = data.get("content")
    if content is not None and not isinstance(content, str):
        raise ValueError("`content` must be a string or null.")
    raw_embeds = data.get("embeds") or []
    if not isinstance(raw_embeds, list):
        raise ValueError("`embeds` must be a list of embed objects.")
    embeds = []
    for index, embed_data in enumerate(raw_embeds):
        if not isinstance(embed_data, dict):
            raise ValueError(f"Embed #{index + 1} must be an object.")
        embeds.append(_build_embed(embed_data, f"Embed #{index + 1}"))
    for label, extra_raw in extras:
        try:
            extra_data = json.loads(extra_raw)
        except json.JSONDecodeError as e:
            raise ValueError(f"Invalid JSON in {label.lower()}: {e}") from e
        if not isinstance(extra_data, dict):
            raise ValueError(f"{label} must be an embed object.")
        embeds.append(_build_embed(extra_data, label))
    if len(embeds) > 10:
        raise ValueError("Discord allows at most 10 embeds per message.")
    if content is None and not embeds:
        raise ValueError("The JSON needs `content` or at least one embed.")
    return content, embeds


embed_group = app_commands.Group(
    name="embed", description="Post and edit messages from raw JSON"
)


@embed_group.command(name="create", description="Post a message from raw JSON")
@app_commands.describe(
    contents='Raw JSON with "content" and/or "embeds"',
    embed_2="2nd embed as a raw JSON object (appended in order)",
    embed_3="3rd embed as a raw JSON object (appended in order)",
    channel="Channel to post in (default: the current channel)",
)
async def embed_create(
    interaction: discord.Interaction,
    contents: str,
    embed_2: str | None = None,
    embed_3: str | None = None,
    channel: discord.TextChannel | None = None,
) -> None:
    if not permissions.is_admin(interaction.user):
        await interaction.response.send_message(
            "You need the Administrator permission or the configured admin role to use this.",
            ephemeral=True,
        )
        return
    try:
        content, embeds = _parse_payload(contents, _extra_embeds(embed_2, embed_3))
    except ValueError as e:
        await interaction.response.send_message(str(e), ephemeral=True)
        return
    target = channel or interaction.channel
    await interaction.response.defer(ephemeral=True)
    try:
        await target.send(content=content, embeds=embeds)
    except discord.HTTPException as e:
        await interaction.followup.send(f"Discord rejected the message: {e}", ephemeral=True)
        return
    await interaction.followup.send(f"✅ Posted in {target.mention}.", ephemeral=True)


@embed_group.command(name="edit", description="Edit a message from raw JSON")
@app_commands.describe(
    message_id="Message link or message ID",
    contents='Raw JSON with "content" and/or "embeds"',
    embed_2="2nd embed as a raw JSON object (appended in order)",
    embed_3="3rd embed as a raw JSON object (appended in order)",
)
async def embed_edit(
    interaction: discord.Interaction,
    message_id: str,
    contents: str,
    embed_2: str | None = None,
    embed_3: str | None = None,
) -> None:
    if not permissions.is_admin(interaction.user):
        await interaction.response.send_message(
            "You need the Administrator permission or the configured admin role to use this.",
            ephemeral=True,
        )
        return
    match = MESSAGE_LINK_RE.fullmatch(message_id.strip())
    if match is not None:
        guild_id, channel_id, target_id = (int(part) for part in match.groups())
        if interaction.guild is None or guild_id != interaction.guild.id:
            await interaction.response.send_message(
                "That message link points to a different server.", ephemeral=True
            )
            return
        channel = None  # resolved from the link below, after the defer
    else:
        channel = interaction.channel
        try:
            target_id = int(message_id.strip())
        except ValueError:
            await interaction.response.send_message(
                "Paste a message link or a message ID.", ephemeral=True
            )
            return
    try:
        content, embeds = _parse_payload(contents, _extra_embeds(embed_2, embed_3))
    except ValueError as e:
        await interaction.response.send_message(str(e), ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    if channel is None:
        try:
            channel = await interaction.guild.fetch_channel(channel_id)
        except discord.HTTPException:
            await interaction.followup.send(
                "I can't access the channel in that link.", ephemeral=True
            )
            return
    if not isinstance(channel, discord.abc.Messageable):
        await interaction.followup.send(
            "That link doesn't point to a text channel.", ephemeral=True
        )
        return
    try:
        message = await channel.fetch_message(target_id)
    except discord.NotFound:
        await interaction.followup.send(
            f"I can't find that message in {channel.mention}.", ephemeral=True
        )
        return
    except discord.HTTPException:
        await interaction.followup.send(
            "Couldn't fetch that message — try again.", ephemeral=True
        )
        return
    try:
        await message.edit(content=content, embeds=embeds)
    except discord.HTTPException as e:
        await interaction.followup.send(f"Discord rejected the edit: {e}", ephemeral=True)
        return
    await interaction.followup.send("✅ Edited the message.", ephemeral=True)


def register(bot: discord.Client) -> None:
    """Add the /embed group to the command tree once."""
    if bot.tree.get_command("embed") is None:
        bot.tree.add_command(embed_group)
