"""Mail: relay DMs between server members and staff, with any number of mail types.

Each mail has its own name, description, ping roles, access roles, category and
contact panel. The panel channel and the log forum are shared by every mail.
Users contact a mail from its panel or by DMing the bot and picking a mail.
"""

from __future__ import annotations

import datetime as dt
import io
import re
import uuid

import discord

from config import config, save
from permissions import AdminOnlyView

REPLY_PREFIX = "Reply from Moderator: "
_CONFIRM_DM = "Your message has been successfully forwarded to the staff team."
_WARN_BEFORE = dt.timedelta(minutes=10)
_CLOSE_ARG = re.compile(r"^(\d+)\s*([mh])$")
_DEFAULT_DESCRIPTION = "Click the button below to get in touch."
# user_id -> the DM they sent before picking a mail; forwarded on selection.
_pending_dms: dict[int, discord.Message] = {}


def _channel_name(name: str) -> str:
    cleaned = re.sub(r"[^a-z0-9._-]+", "-", name.lower()).strip("-")
    return cleaned[:100] or "user"


def _new_mail_id() -> str:
    return uuid.uuid4().hex[:8]


def find_mail_by_name(name: str) -> tuple[str, dict] | None:
    """The (mail_id, mail) whose name matches, ignoring case."""
    wanted = name.strip().casefold()
    for mail_id, mail in config["mails"].items():
        if mail["name"].casefold() == wanted:
            return mail_id, mail
    return None


async def mail_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[discord.app_commands.Choice[str]]:
    wanted = current.casefold()
    return [
        discord.app_commands.Choice(name=mail["name"], value=mail["name"])
        for mail in config["mails"].values()
        if wanted in mail["name"].casefold()
    ][:25]


def _channel_for_user(user_id: int, mail_id: str) -> int | None:
    """The open channel id for this user and mail, if any."""
    for channel_id, record in config["mail_channels"].items():
        if record.get("user_id") == user_id and record.get("mail_id") == mail_id:
            return int(channel_id)
    return None


def _open_channels(
    guild: discord.Guild, user_id: int
) -> list[tuple[str, discord.TextChannel]]:
    """Every open channel for this user whose mail still exists."""
    result = []
    for channel_id, record in list(config["mail_channels"].items()):
        if record.get("user_id") != user_id:
            continue
        channel = guild.get_channel(int(channel_id))
        if not isinstance(channel, discord.TextChannel):
            continue
        if record.get("mail_id") not in config["mails"]:
            continue
        result.append((record["mail_id"], channel))
    return result


def is_moderator(member: discord.Member) -> bool:
    """Administrators and anyone holding any of a mail's access roles."""
    if member.guild_permissions.administrator:
        return True
    for mail in config["mails"].values():
        for role_id in mail.get("access_role_ids") or []:
            role = member.guild.get_role(role_id)
            if role is not None and role in member.roles:
                return True
    return False


def can_access_mail(member: discord.Member, mail_id: str) -> bool:
    """Administrators and holders of any of this mail's access roles."""
    if member.guild_permissions.administrator:
        return True
    mail = config["mails"].get(mail_id)
    for role_id in (mail or {}).get("access_role_ids") or []:
        role = member.guild.get_role(role_id)
        if role is not None and role in member.roles:
            return True
    return False


async def _ensure_category(
    guild: discord.Guild, mail_id: str
) -> discord.CategoryChannel | None:
    """Get (or create) this mail's staff-only category and keep permissions in sync."""
    mail = config["mails"].get(mail_id)
    if mail is None:
        return None
    roles = [
        role
        for rid in mail.get("access_role_ids") or []
        if (role := guild.get_role(rid)) is not None
    ]
    if not roles:
        return None
    overwrites = {
        guild.default_role: discord.PermissionOverwrite(view_channel=False),
        **{
            role: discord.PermissionOverwrite(
                view_channel=True, send_messages=True, read_message_history=True
            )
            for role in roles
        },
        guild.me: discord.PermissionOverwrite(
            view_channel=True,
            send_messages=True,
            read_message_history=True,
            manage_channels=True,
            manage_messages=True,
        ),
    }
    category = guild.get_channel(mail["category_id"]) if mail.get("category_id") else None
    if isinstance(category, discord.CategoryChannel):
        await category.edit(name=mail["name"], overwrites=overwrites)
        return category
    category = await guild.create_category(mail["name"], overwrites=overwrites)
    mail["category_id"] = category.id
    save()
    return category


async def ensure_mail_channel(
    guild: discord.Guild, member: discord.Member, mail_id: str
) -> tuple[discord.TextChannel | None, bool]:
    """Return (channel, created) for this member's conversation in a mail."""
    mail = config["mails"].get(mail_id)
    if mail is None:
        return None, False
    existing = _channel_for_user(member.id, mail_id)
    if existing is not None:
        channel = guild.get_channel(existing)
        if channel is not None:
            return channel, False
        config["mail_channels"].pop(str(existing), None)
        config["mail_last_reply"].pop(str(existing), None)
        save()
    try:
        category = await _ensure_category(guild, mail_id)
        if category is None:
            return None, False
        channel = await category.create_text_channel(
            name=_channel_name(member.name),
            topic=f"{mail['name']} with {member.name} ({member.id})",
        )
    except discord.Forbidden:
        return None, False
    config["mail_channels"][str(channel.id)] = {
        "user_id": member.id,
        "mail_id": mail_id,
    }
    save()
    await _ensure_log_thread(channel)
    return channel, True


async def announce_new_channel(
    channel: discord.TextChannel,
    member: discord.Member,
    mail_id: str,
    *,
    ping: bool = True,
) -> None:
    """First message in the channel: who they are, past mails, and the commands."""
    mail = config["mails"].get(mail_id) or {}
    mail_name = mail.get("name", "Mail")
    guild = channel.guild
    embed = discord.Embed(
        title=f"New {mail_name} from {member.name}"[:256],
        description=(
            "Reply with `&reply <message>` (or `&r`) — `&edit <message>` fixes the last "
            "reply — close with `&close` or the button. `&alert` pings you on every user reply."
        ),
        color=discord.Color.blurple(),
    )
    embed.add_field(name="Mail", value=mail_name, inline=True)
    embed.add_field(name="User", value=f"{member.name} ({member.id})", inline=True)
    if member.joined_at is not None:
        joined = int(member.joined_at.timestamp())
        embed.add_field(name="Joined", value=f"<t:{joined}:F> (<t:{joined}:R>)", inline=True)
    created = int(member.created_at.timestamp())
    embed.add_field(name="Account created", value=f"<t:{created}:F> (<t:{created}:R>)", inline=True)
    top_roles = sorted(
        (r for r in member.roles if r != guild.default_role),
        key=lambda r: r.position,
        reverse=True,
    )[:15]
    embed.add_field(
        name="Top roles",
        value=", ".join(r.name for r in top_roles)[:1024] or "None",
        inline=False,
    )
    history = config["mail_history"].get(str(member.id), [])
    if history:
        links = "\n".join(
            f"[{entry['title']}](https://discord.com/channels/{guild.id}/{entry['thread']})"
            for entry in history
        )
        embed.add_field(name="Past mails", value=links[:1024], inline=False)
    ping_roles = (
        [r for rid in mail.get("ping_role_ids", []) if (r := guild.get_role(rid))]
        if ping
        else []
    )
    await channel.send(
        content=" ".join(r.mention for r in ping_roles) or None,
        embed=embed,
        view=MailCloseView(),
        allowed_mentions=discord.AllowedMentions(roles=ping_roles),
    )


def _user_embed(author: discord.abc.User, text: str) -> discord.Embed:
    return discord.Embed(
        title=f"From {author.name}", description=text[:4096], color=discord.Color.blue()
    )


def _reply_embed(moderator_name: str, text: str) -> discord.Embed:
    return discord.Embed(
        title=f"{REPLY_PREFIX}{moderator_name}",
        description=text[:4096],
        color=discord.Color.green(),
    )


def _transcript_title(mail_name: str, user_name: str) -> str:
    """Forum thread title: the mail first, then the user and the date."""
    return f"{mail_name} — {user_name} — {dt.datetime.now():%Y-%m-%d}"[:100]


async def handle_typing(bot: discord.Client, user: discord.abc.User) -> None:
    """Show the bot's typing indicator in the user's open mail channels."""
    if user.bot:
        return
    guild = bot.get_guild(config["guild_id"]) if config["guild_id"] else None
    if guild is None:
        return
    for channel_id, record in list(config["mail_channels"].items()):
        if record.get("user_id") != user.id:
            continue
        channel = guild.get_channel(int(channel_id))
        if not isinstance(channel, discord.TextChannel):
            continue
        try:
            async with channel.typing():
                pass
        except discord.HTTPException:
            pass


async def handle_member_remove(member: discord.Member) -> None:
    """Tell staff when a mail's user leaves the server mid-conversation."""
    for channel_id, record in list(config["mail_channels"].items()):
        if record.get("user_id") != member.id:
            continue
        channel = member.guild.get_channel(int(channel_id))
        if not isinstance(channel, discord.TextChannel):
            continue
        try:
            await channel.send(
                f"⚠️ {member.name} ({member.id}) is no longer in the server — "
                "their messages can't be relayed to this mail anymore."
            )
        except discord.HTTPException:
            pass


def _make_files(
    downloaded: list[tuple[str, bytes, bool]],
) -> list[discord.File]:
    return [
        discord.File(io.BytesIO(data), filename=filename, spoiler=spoiler)
        for filename, data, spoiler in downloaded
    ]


async def _relay_user_message(
    channel: discord.TextChannel,
    member: discord.Member,
    message: discord.Message,
    guild: discord.Guild,
) -> None:
    """Copy the user's DM (text and attachments) into their mail channel."""
    await cancel_scheduled_close(channel)
    text = message.content.strip()
    downloaded: list[tuple[str, bytes, bool]] = []
    fallback: list[str] = []
    for attachment in message.attachments:
        if attachment.size > guild.filesize_limit:
            fallback.append(attachment.url)
            continue
        try:
            data = await attachment.read()
        except discord.HTTPException:
            fallback.append(attachment.url)
            continue
        downloaded.append((attachment.filename, data, attachment.is_spoiler()))
    if fallback:
        text = "\n".join([text or "[attachment]", *fallback])
    elif not text and not downloaded:
        text = "[no text]"
    # Ping moderators who opted into alerts on this mail (restricted so nothing else pings).
    alert_ids = config["mail_alerts"].get(str(channel.id), [])
    ping = " ".join(f"<@{uid}>" for uid in alert_ids) or None
    mentions = discord.AllowedMentions(
        users=[discord.Object(id=uid) for uid in alert_ids]
    )
    embed = _user_embed(member, text)
    try:
        await channel.send(
            embed=embed,
            files=_make_files(downloaded),
            content=ping,
            allowed_mentions=mentions,
        )
    except discord.HTTPException:
        # Copying the files failed (e.g. upload too large) — keep the message as links.
        links = "\n".join(a.url for a in message.attachments)
        await channel.send(
            embed=_user_embed(member, "\n".join(filter(None, [text, links]))),
            content=ping,
            allowed_mentions=mentions,
        )
    await _log_mail_message(channel, embed, downloaded)


class MailSelectButton(discord.ui.Button):
    """One mail in the DM picker; opens that mail and forwards the pending DM."""

    def __init__(self, user_id: int, mail_id: str, name: str):
        super().__init__(
            label=name[:80],
            style=discord.ButtonStyle.blurple,
            custom_id=f"mail_dm:{user_id}:{mail_id}",
        )
        self.select_user_id = user_id
        self.mail_id = mail_id

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.select_user_id:
            await interaction.response.send_message(
                "This menu belongs to someone else.", ephemeral=True
            )
            return
        guild = interaction.client.get_guild(config["guild_id"]) if config["guild_id"] else None
        mail = config["mails"].get(self.mail_id)
        if guild is None or mail is None:
            await interaction.response.edit_message(
                content="That mail isn't available anymore.", view=None
            )
            return
        member = guild.get_member(self.select_user_id)
        if member is None:
            try:
                member = await guild.fetch_member(self.select_user_id)
            except discord.HTTPException:
                member = None
        if member is None:
            await interaction.response.send_message(
                "You need to be a member of the server to contact the staff team.",
                ephemeral=True,
            )
            return
        await interaction.response.defer()
        channel, created = await ensure_mail_channel(guild, member, self.mail_id)
        if channel is None:
            await interaction.edit_original_response(
                content="I couldn't open that mail — ask an admin to run `/setup`."
            )
            return
        if created:
            await announce_new_channel(channel, member, self.mail_id)
        pending = _pending_dms.pop(self.select_user_id, None)
        if pending is not None:
            await _relay_user_message(channel, member, pending, guild)
        if created:
            try:
                await member.send(_CONFIRM_DM)
            except discord.HTTPException:
                pass
        await interaction.edit_original_response(
            content=f"Your conversation with **{mail['name']}** is open — "
            "message me here anytime.",
            view=None,
        )


class MailSelectView(discord.ui.View):
    """DM menu: one button per mail."""

    def __init__(self, user_id: int):
        super().__init__(timeout=600)
        for mail_id, mail in list(config["mails"].items())[:25]:
            self.add_item(MailSelectButton(user_id, mail_id, mail["name"]))


async def handle_dm(message: discord.Message, guild: discord.Guild | None) -> None:
    """Forward a user's DM into their mail channel, or ask which mail they want."""
    if guild is None:
        return
    member = guild.get_member(message.author.id)
    if member is None:
        try:
            member = await guild.fetch_member(message.author.id)
        except discord.NotFound:
            member = None
        except discord.HTTPException:
            return  # API hiccup — don't claim they aren't a member
    if member is None:
        try:
            await message.channel.send(
                "You need to be a member of the server to contact the staff team."
            )
        except discord.HTTPException:
            pass
        return
    if not config["mails"]:
        try:
            await message.channel.send("Mail isn't configured yet. Ask an admin to run `/setup`.")
        except discord.HTTPException:
            pass
        return
    channels = _open_channels(guild, member.id)
    if len(channels) == 1:
        # A single open conversation: forward straight there.
        await _relay_user_message(channels[0][1], member, message, guild)
        return
    # No open mail, or several — let them pick. The DM is forwarded on selection.
    _pending_dms[member.id] = message
    try:
        await message.channel.send(
            "Which mail would you like to contact?",
            view=MailSelectView(member.id),
            allowed_mentions=discord.AllowedMentions.none(),
        )
    except discord.HTTPException:
        pass


def parse_close_delay(text: str) -> dt.timedelta | None:
    """Parse a `&close` interval like '10m' or '1h'; None if it isn't one."""
    match = _CLOSE_ARG.fullmatch(text.strip().lower())
    if match is None:
        return None
    amount = int(match.group(1))
    if amount <= 0:
        return None
    return dt.timedelta(minutes=amount) if match.group(2) == "m" else dt.timedelta(hours=amount)


def _format_delay(delta: dt.timedelta) -> str:
    minutes = max(1, int((delta.total_seconds() + 59) // 60))
    hours, minutes = divmod(minutes, 60)
    if hours and minutes:
        return f"{hours}h {minutes}m"
    if hours:
        return f"{hours} hour{'s' if hours != 1 else ''}"
    return f"{minutes} minute{'s' if minutes != 1 else ''}"


async def _notify_closing(
    channel: discord.TextChannel, user_id: str, remaining: dt.timedelta
) -> None:
    """Warn staff and DM the opener that the scheduled close is soon."""
    member = channel.guild.get_member(int(user_id))
    if member is None:
        try:
            member = await channel.guild.fetch_member(int(user_id))
        except discord.HTTPException:
            member = None
    delivered = False
    if member is not None:
        try:
            await member.send(
                f"This mail will close in {_format_delay(remaining)} unless you reply. "
                "A reply keeps it open."
            )
            delivered = True
        except discord.HTTPException:
            pass
    notice = (
        f"⏳ This mail closes in {_format_delay(remaining)} unless someone replies."
        if delivered
        else f"⏳ This mail closes in {_format_delay(remaining)} unless someone replies. "
        "Couldn't DM the user about it."
    )
    try:
        await channel.send(notice)
    except discord.HTTPException:
        pass


async def schedule_close(
    channel: discord.TextChannel, user_id: str, delay: dt.timedelta
) -> None:
    entry = {
        "user_id": str(user_id),
        "close_at": (dt.datetime.now(dt.timezone.utc) + delay).isoformat(),
        "warned": False,
    }
    config["mail_closes"][str(channel.id)] = entry
    save()
    await channel.send(
        f"This mail will close in {_format_delay(delay)} unless the user or a moderator replies."
    )
    if delay <= _WARN_BEFORE:
        entry["warned"] = True
        save()
        await _notify_closing(channel, str(user_id), delay)


async def cancel_scheduled_close(channel: discord.TextChannel) -> None:
    """A user message or a moderator &reply keeps the mail open; chatter doesn't."""
    if config["mail_closes"].pop(str(channel.id), None) is None:
        return
    save()
    try:
        await channel.send("Scheduled close cancelled.")
    except discord.HTTPException:
        pass


class MailCloseView(discord.ui.View):
    """Persistent Close button shown in every mail channel."""

    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Close", style=discord.ButtonStyle.red, emoji="🗑️", custom_id="close_mail"
    )
    async def close(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        record = config["mail_channels"].get(str(interaction.channel_id))
        if record is None:
            await interaction.response.send_message(
                "This isn't an active mail.", ephemeral=True
            )
            return
        if (
            interaction.guild is None
            or not isinstance(interaction.user, discord.Member)
            or not can_access_mail(interaction.user, record["mail_id"])
        ):
            await interaction.response.send_message(
                "Only staff for this mail can close it.", ephemeral=True
            )
            return
        await interaction.response.defer(ephemeral=True)
        await _close_modmail(interaction.channel, str(record["user_id"]))


async def _edit_last_reply(message: discord.Message, user_id: str, text: str) -> None:
    """Rewrite the last moderator reply in the channel and in the user's DMs."""
    if not text:
        await message.channel.send("Usage: `&edit <new text>` — edits the last reply sent.")
        return
    last = config["mail_last_reply"].get(str(message.channel.id))
    if not last:
        await message.channel.send("There's no recent reply to edit.")
        return
    embed = _reply_embed(last["moderator"], text)
    edited_channel = False
    try:
        record = await message.channel.fetch_message(last["channel_message_id"])
        await record.edit(embed=embed)
        edited_channel = True
    except discord.HTTPException:
        pass
    dm_message_id = last.get("dm_message_id")
    edited_dm = False
    if dm_message_id:
        target = message.guild.get_member(int(user_id))
        if target is None:
            try:
                target = await message.guild.fetch_member(int(user_id))
            except discord.HTTPException:
                target = None
        if target is not None:
            try:
                dm = target.dm_channel or await target.create_dm()
                dm_message = await dm.fetch_message(dm_message_id)
                await dm_message.edit(embed=embed)
                edited_dm = True
            except discord.HTTPException:
                pass
    log_message_id = last.get("log_message_id")
    if log_message_id:
        log_thread = await _get_log_thread(message.channel)
        if log_thread is not None:
            try:
                log_message = await log_thread.fetch_message(log_message_id)
                await log_message.edit(embed=embed)
            except discord.HTTPException:
                pass
    if not edited_channel and not edited_dm:
        await message.channel.send("Couldn't edit the last reply — it may have been deleted.")
    elif dm_message_id and not edited_dm:
        await message.channel.send(
            "Edited the channel copy, but couldn't update the user's DM."
        )
    try:
        await message.delete()
    except discord.HTTPException:
        pass


async def handle_staff(message: discord.Message) -> None:
    """Handle `&reply`/`&r`, `&edit`, `&close [10m|1h]`, `&alert` and `&id` in a mail."""
    record = config["mail_channels"].get(str(message.channel.id))
    if (
        record is None
        or not isinstance(message.author, discord.Member)
        or not can_access_mail(message.author, record["mail_id"])
    ):
        return
    user_id = str(record["user_id"])
    content = message.content.strip()
    lower = content.lower()
    if lower == "&close" or lower.startswith("&close "):
        if lower == "&close":
            await _close_modmail(message.channel, user_id)
            return
        delay = parse_close_delay(content[6:])
        if delay is None:
            await message.channel.send(
                "Usage: `&close` to close now, `&close 10m` or `&close 1h` to schedule it."
            )
        else:
            await schedule_close(message.channel, user_id, delay)
        return
    if lower == "&alert":
        alerts = config["mail_alerts"].setdefault(str(message.channel.id), [])
        if message.author.id in alerts:
            alerts.remove(message.author.id)
            state = "will no longer be pinged"
        else:
            alerts.append(message.author.id)
            state = "will now be pinged"
        save()
        await message.channel.send(
            f"{message.author.mention} {state} whenever the user replies."
        )
        return
    if lower == "&id":
        await message.channel.send(f"User ID:\n```\n{user_id}\n```")
        return
    if lower == "&edit" or lower.startswith("&edit "):
        await _edit_last_reply(message, user_id, content[5:].strip())
        return
    if lower.startswith("&reply "):
        reply = content[7:].strip()
    elif lower.startswith("&r "):
        reply = content[3:].strip()
    else:
        return
    if not reply:
        return
    # Only an actual reply counts as activity — other staff chatter leaves the
    # scheduled close in place.
    await cancel_scheduled_close(message.channel)
    target = message.guild.get_member(int(user_id))
    if target is None:
        try:
            target = await message.guild.fetch_member(int(user_id))
        except discord.HTTPException:
            target = None
    embed = _reply_embed(message.author.name, reply)
    delivered = False
    dm_message = None
    if target is not None:
        try:
            dm_message = await target.send(embed=embed)
            delivered = True
        except discord.HTTPException:
            pass
    record_message = await message.channel.send(embed=embed)
    log_message = await _log_mail_message(message.channel, embed)
    config["mail_last_reply"][str(message.channel.id)] = {
        "moderator": message.author.name,
        "dm_message_id": dm_message.id if dm_message is not None else None,
        "channel_message_id": record_message.id,
        "log_message_id": log_message.id if log_message is not None else None,
    }
    save()
    if not delivered:
        await message.channel.send(
            "Couldn't DM the user — they may have DMs closed or left the server."
        )
    try:
        await message.delete()  # keep the channel clean — the embed is the record
    except discord.HTTPException:
        pass


async def _get_log_thread(channel: discord.TextChannel) -> discord.Thread | None:
    """The live log thread for this mail, if one has been created."""
    record = config["mail_channels"].get(str(channel.id))
    thread_id = record.get("log_thread_id") if record else None
    if not thread_id:
        return None
    guild = channel.guild
    thread = guild.get_channel(int(thread_id))
    if isinstance(thread, discord.Thread):
        return thread
    try:
        thread = await guild.fetch_channel(int(thread_id))
    except discord.HTTPException:
        return None
    return thread if isinstance(thread, discord.Thread) else None


async def _ensure_log_thread(channel: discord.TextChannel) -> discord.Thread | None:
    """Create this mail's log forum thread on first use (at mail open)."""
    record = config["mail_channels"].get(str(channel.id))
    if record is None:
        return None
    thread_id = record.get("log_thread_id")
    if thread_id:
        guild = channel.guild
        thread = guild.get_channel(int(thread_id))
        if isinstance(thread, discord.Thread):
            return thread
        try:
            thread = await guild.fetch_channel(int(thread_id))
        except discord.NotFound:
            record.pop("log_thread_id", None)
            record.pop("log_title", None)
            save()
        except discord.HTTPException:
            return None
        else:
            if isinstance(thread, discord.Thread):
                return thread
            record.pop("log_thread_id", None)
            record.pop("log_title", None)
            save()
    forum_id = config["mail_log_channel_id"]
    forum = channel.guild.get_channel(forum_id) if forum_id else None
    if not isinstance(forum, discord.ForumChannel):
        return None
    mail = config["mails"].get(record.get("mail_id")) or {}
    mail_name = mail.get("name", "Mail")
    user_id = record.get("user_id")
    member = (
        channel.guild.get_member(int(user_id)) if user_id is not None else None
    )
    user_name = member.name if member is not None else channel.name
    title = _transcript_title(mail_name, user_name)
    try:
        created = await forum.create_thread(
            name=title,
            content=f"Mail opened — {mail_name} with {user_name} ({user_id})",
            allowed_mentions=discord.AllowedMentions.none(),
        )
    except discord.HTTPException as e:
        print(f"Couldn't create mail log thread: {e}")
        return None
    record["log_thread_id"] = created.thread.id
    record["log_title"] = title
    save()
    return created.thread


async def _log_mail_message(
    channel: discord.TextChannel,
    embed: discord.Embed,
    downloaded: list[tuple[str, bytes, bool]] | None = None,
) -> discord.Message | None:
    """Append one user or moderator reply to the mail's live log thread."""
    thread = await _ensure_log_thread(channel)
    if thread is None:
        return None
    if thread.archived:
        try:
            await thread.edit(archived=False)
        except discord.HTTPException as e:
            print(f"Couldn't unarchive mail log thread: {e}")
            return None
    try:
        return await thread.send(
            embed=embed,
            files=_make_files(downloaded or []),
            allowed_mentions=discord.AllowedMentions.none(),
        )
    except discord.HTTPException as e:
        print(f"Mail log failed: {e}")
        return None


async def _close_modmail(channel: discord.TextChannel, user_id: str) -> None:
    # This close replaces any scheduled one.
    if config["mail_closes"].pop(str(channel.id), None) is not None:
        save()
    if config["mail_alerts"].pop(str(channel.id), None) is not None:
        save()
    if config["mail_last_reply"].pop(str(channel.id), None) is not None:
        save()
    record = config["mail_channels"].get(str(channel.id))
    mail = config["mails"].get(record["mail_id"]) if record else None
    mail_name = mail["name"] if mail else "Mail"
    guild = channel.guild
    member = guild.get_member(int(user_id))
    if member is None:
        try:
            member = await guild.fetch_member(int(user_id))
        except discord.HTTPException:
            member = None
    if record is not None and record.get("log_thread_id"):
        # Link the live log thread from the user's next mail info card.
        user_name = member.name if member is not None else channel.name
        title = record.get("log_title") or _transcript_title(mail_name, user_name)
        config["mail_history"].setdefault(str(user_id), []).append(
            {"thread": record["log_thread_id"], "title": title}
        )
    config["mail_channels"].pop(str(channel.id), None)
    save()
    if member is not None:
        try:
            await member.send("Your mail has been closed. You can message here again anytime.")
        except discord.HTTPException:
            pass
    await channel.delete()


async def process_scheduled_closes(bot: discord.Client) -> None:
    """Run every minute: warn 10 minutes before a scheduled close and close when due."""
    guild = bot.get_guild(config["guild_id"]) if config["guild_id"] else None
    if guild is None:
        return
    now = dt.datetime.now(dt.timezone.utc)
    changed = False
    for channel_id, entry in list(config["mail_closes"].items()):
        try:
            close_at = dt.datetime.fromisoformat(entry["close_at"])
            user_id = str(entry["user_id"])
        except (KeyError, ValueError):
            config["mail_closes"].pop(channel_id, None)
            changed = True
            continue
        if close_at.tzinfo is None:
            close_at = close_at.replace(tzinfo=dt.timezone.utc)
        channel = guild.get_channel(int(channel_id))
        if channel is None:
            try:
                channel = await guild.fetch_channel(int(channel_id))
            except discord.NotFound:
                channel = None
            except discord.HTTPException:
                continue  # transient — retry next tick
        if channel is None:
            config["mail_closes"].pop(channel_id, None)
            config["mail_alerts"].pop(channel_id, None)
            config["mail_last_reply"].pop(channel_id, None)
            record = config["mail_channels"].get(channel_id)
            if record is not None and str(record.get("user_id")) == user_id:
                config["mail_channels"].pop(channel_id, None)
            changed = True
            continue
        if now >= close_at:
            try:
                await _close_modmail(channel, user_id)
            except discord.HTTPException as e:
                print(f"Scheduled mail close failed: {e}")
            continue
        if not entry.get("warned") and now >= close_at - _WARN_BEFORE:
            entry["warned"] = True
            save()
            await _notify_closing(channel, user_id, close_at - now)
    if changed:
        save()


def _panel_embed(mail: dict) -> discord.Embed:
    return discord.Embed(
        title=mail["name"][:256],
        description=(mail.get("description") or _DEFAULT_DESCRIPTION)[:4096],
        color=discord.Color.blurple(),
    )


class MailPanelView(discord.ui.View):
    """Persistent contact panel for one mail — its button opens that mail directly."""

    def __init__(self, mail_id: str):
        super().__init__(timeout=None)
        self.mail_id = mail_id
        mail = config["mails"].get(mail_id)
        button = discord.ui.Button(
            label=(mail["name"] if mail else "Contact")[:80],
            style=discord.ButtonStyle.blurple,
            custom_id=f"mail_open:{mail_id}",
        )
        button.callback = self.open
        self.add_item(button)

    async def open(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        member = interaction.user if isinstance(interaction.user, discord.Member) else None
        mail = config["mails"].get(self.mail_id)
        if guild is None or member is None or mail is None:
            await interaction.response.send_message(
                "You need to be in the server to contact the staff team.", ephemeral=True
            )
            return
        await interaction.response.defer(ephemeral=True)
        channel, created = await ensure_mail_channel(guild, member, self.mail_id)
        if channel is None:
            await interaction.followup.send(
                "I couldn't open this mail — ask an admin to run `/setup`.", ephemeral=True
            )
            return
        if created:
            await announce_new_channel(channel, member, self.mail_id)
        try:
            await member.send(
                f"Your conversation with **{mail['name']}** is open — "
                "message me here anytime."
            )
        except discord.HTTPException:
            pass
        await interaction.followup.send(
            f"✅ You can DM me to reach **{mail['name']}**.", ephemeral=True
        )


async def publish_panels(guild: discord.Guild) -> None:
    """Post or refresh one panel per mail in the shared panel channel."""
    channel_id = config["mail_panel_channel_id"]
    channel = guild.get_channel(channel_id) if channel_id else None
    if not isinstance(channel, discord.TextChannel):
        return
    for mail_id, mail in config["mails"].items():
        embed = _panel_embed(mail)
        view = MailPanelView(mail_id)
        message_id = mail.get("panel_message_id")
        if message_id:
            try:
                message = await channel.fetch_message(message_id)
                await message.edit(embed=embed, view=view)
                continue
            except discord.NotFound:
                pass
            except discord.HTTPException:
                continue
        try:
            message = await channel.send(embed=embed, view=view)
        except discord.HTTPException:
            continue
        mail["panel_message_id"] = message.id
        save()


class MailSetupView(AdminOnlyView):
    """Setup page: pick a mail to configure, plus the shared panel channel and log forum."""

    def __init__(self, guild: discord.Guild):
        super().__init__(timeout=300)
        self.guild = guild
        options = [
            discord.SelectOption(
                label=mail["name"][:100],
                description=(mail.get("description") or "")[:100] or None,
                value=mail_id,
            )
            for mail_id, mail in list(config["mails"].items())[:24]
        ]
        options.append(discord.SelectOption(label="➕ Create a new mail", value="__new__"))
        self.mail_select = discord.ui.Select(
            placeholder="Select a mail to configure", options=options, row=0
        )
        self.mail_select.callback = self._pick
        self.add_item(self.mail_select)
        panel_default = (
            [guild.get_channel(config["mail_panel_channel_id"])]
            if config["mail_panel_channel_id"]
            and guild.get_channel(config["mail_panel_channel_id"])
            else []
        )
        self.panel_select = discord.ui.ChannelSelect(
            placeholder="Panel channel (shared by every mail)",
            channel_types=[discord.ChannelType.text],
            min_values=0,
            max_values=1,
            row=1,
            default_values=panel_default,
        )
        log_default = (
            [guild.get_channel(config["mail_log_channel_id"])]
            if config["mail_log_channel_id"]
            and guild.get_channel(config["mail_log_channel_id"])
            else []
        )
        self.log_select = discord.ui.ChannelSelect(
            placeholder="Log forum for closed mails (shared)",
            channel_types=[discord.ChannelType.forum],
            min_values=0,
            max_values=1,
            row=2,
            default_values=log_default,
        )
        for select in (self.panel_select, self.log_select):
            select.callback = self._ack
            self.add_item(select)

    def content(self) -> str:
        names = ", ".join(mail["name"] for mail in config["mails"].values())[:1000]
        return (
            "**Mail setup** — select a mail to configure it, or create a new one. "
            "The panel channel and log forum are shared by all mails."
            + (f"\nActive mails: {names}" if names else "\nNo mails yet — create one.")
        )

    async def _ack(self, interaction: discord.Interaction) -> None:
        # Selects are only read when "Save" is pressed — just acknowledge the pick.
        await interaction.response.defer()

    async def _pick(self, interaction: discord.Interaction) -> None:
        mail_id = self.mail_select.values[0]
        view = MailConfigView(
            interaction.guild, None if mail_id == "__new__" else mail_id
        )
        await interaction.response.edit_message(content=view.summary(), view=view)

    @discord.ui.button(label="Save shared settings", style=discord.ButtonStyle.green, row=3)
    async def save(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        guild = interaction.guild
        panel_channels = self.panel_select.values or self.panel_select.default_values
        log_channels = self.log_select.values or self.log_select.default_values
        new_panel_id = panel_channels[0].id if panel_channels else None
        old_panel_id = config["mail_panel_channel_id"]
        old_panel_channel = guild.get_channel(old_panel_id) if old_panel_id else None
        # Reposting every panel can take a moment — acknowledge first.
        await interaction.response.defer()
        if new_panel_id != old_panel_id:
            if old_panel_channel is not None:
                for mail in config["mails"].values():
                    message_id = mail.get("panel_message_id")
                    if not message_id:
                        continue
                    try:
                        await (await old_panel_channel.fetch_message(message_id)).delete()
                    except discord.HTTPException:
                        pass
            for mail in config["mails"].values():
                mail["panel_message_id"] = None
        config["mail_panel_channel_id"] = new_panel_id
        config["mail_log_channel_id"] = log_channels[0].id if log_channels else None
        save()
        if new_panel_id is not None:
            await publish_panels(guild)
        view = MailSetupView(guild)
        await interaction.edit_original_response(
            content="✅ Shared mail settings saved.\n\n" + view.content(), view=view
        )

    @discord.ui.button(label="← Back", style=discord.ButtonStyle.grey, row=3)
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        from views import SetupMenuView

        await interaction.response.edit_message(
            content="**Setup** — what do you want to configure?",
            view=SetupMenuView(interaction.guild),
        )


class MailNameModal(discord.ui.Modal, title="Mail name"):
    name = discord.ui.TextInput(label="Name", max_length=100)

    def __init__(self, view: MailConfigView):
        super().__init__()
        self.parent_view = view
        self.name.default = view.name

    async def on_submit(self, interaction: discord.Interaction) -> None:
        self.parent_view.name = str(self.name.value).strip()
        await interaction.response.edit_message(content=self.parent_view.summary())


class MailDescriptionModal(discord.ui.Modal, title="Mail description"):
    description = discord.ui.TextInput(
        label="Description",
        style=discord.TextStyle.paragraph,
        max_length=4000,
        required=False,
    )

    def __init__(self, view: MailConfigView):
        super().__init__()
        self.parent_view = view
        self.description.default = view.description or ""

    async def on_submit(self, interaction: discord.Interaction) -> None:
        self.parent_view.description = str(self.description.value).strip()
        await interaction.response.edit_message(content=self.parent_view.summary())


class MailConfigView(AdminOnlyView):
    """Setup page for one mail: name, description, ping roles and access roles."""

    def __init__(self, guild: discord.Guild, mail_id: str | None):
        super().__init__(timeout=300)
        self.guild = guild
        self.mail_id = mail_id if mail_id in config["mails"] else None
        mail = config["mails"].get(self.mail_id) if self.mail_id else None
        self.name = mail["name"] if mail else ""
        self.description = (mail.get("description") or "") if mail else ""
        ping_default = [
            guild.get_role(rid)
            for rid in (mail or {}).get("ping_role_ids", [])
            if guild.get_role(rid)
        ]
        self.ping_select = discord.ui.RoleSelect(
            placeholder="Roles pinged when a new mail opens",
            min_values=0,
            max_values=10,
            row=1,
            default_values=ping_default,
        )
        access_default = [
            guild.get_role(rid)
            for rid in (mail or {}).get("access_role_ids", [])
            if guild.get_role(rid)
        ]
        self.access_select = discord.ui.RoleSelect(
            placeholder="Access roles (see this mail's channels)",
            min_values=0,
            max_values=10,
            row=2,
            default_values=access_default,
        )
        for select in (self.ping_select, self.access_select):
            select.callback = self._ack
            self.add_item(select)

    def summary(self) -> str:
        # Untouched selects return SelectDefaultValue objects (id + type only), so
        # resolve them back to roles before mentioning anything.
        ping_ids = [
            r.id for r in (self.ping_select.values or self.ping_select.default_values)
        ]
        access_ids = [
            r.id for r in (self.access_select.values or self.access_select.default_values)
        ]
        pings = (
            ", ".join(
                role.mention
                for rid in ping_ids
                if (role := self.guild.get_role(rid)) is not None
            )
            or "None"
        )
        access_text = (
            ", ".join(
                role.mention
                for rid in access_ids
                if (role := self.guild.get_role(rid)) is not None
            )
            or "Not set"
        )
        description = self.description or "(none)"
        return (
            f"**Mail: {self.name or '(new mail)'}**\n"
            f"Description: {description[:900]}\n"
            f"Ping roles: {pings}\n"
            f"Access roles: {access_text}"
        )

    async def _ack(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()

    @discord.ui.button(label="Set name", style=discord.ButtonStyle.blurple, row=0)
    async def set_name(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(MailNameModal(self))

    @discord.ui.button(label="Set description", style=discord.ButtonStyle.blurple, row=0)
    async def set_description(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await interaction.response.send_modal(MailDescriptionModal(self))

    @discord.ui.button(label="Save mail", style=discord.ButtonStyle.green, row=3)
    async def save(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        guild = interaction.guild
        if not self.name.strip():
            await interaction.response.send_message("Set a name for the mail first.", ephemeral=True)
            return
        access = self.access_select.values or self.access_select.default_values
        if not access:
            await interaction.response.send_message(
                "Pick at least one access role for this mail.", ephemeral=True
            )
            return
        access_roles = [guild.get_role(role.id) for role in access]
        if any(role is None for role in access_roles):
            await interaction.response.send_message(
                "One of those roles doesn't exist anymore.", ephemeral=True
            )
            return
        ping_roles = self.ping_select.values or self.ping_select.default_values
        if self.mail_id is None:
            self.mail_id = _new_mail_id()
            config["mails"][self.mail_id] = {
                "category_id": None,
                "panel_message_id": None,
            }
        mail = config["mails"][self.mail_id]
        mail["name"] = self.name.strip()[:100]
        mail["description"] = self.description.strip()[:4000] or None
        mail["ping_role_ids"] = [role.id for role in ping_roles]
        mail["access_role_ids"] = [role.id for role in access_roles]
        save()
        # Category creation can take a few seconds — acknowledge first.
        await interaction.response.defer()
        try:
            await _ensure_category(guild, self.mail_id)
        except discord.Forbidden:
            await interaction.edit_original_response(
                content="I can't create the mail category — I need the Manage Channels permission."
            )
            return
        await publish_panels(guild)
        view = MailSetupView(guild)
        await interaction.edit_original_response(content="✅ Mail saved.\n\n" + view.content(), view=view)

    @discord.ui.button(label="← Back", style=discord.ButtonStyle.grey, row=3)
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        view = MailSetupView(interaction.guild)
        await interaction.response.edit_message(content=view.content(), view=view)
