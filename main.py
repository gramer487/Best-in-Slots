"""LFG bot: self-role panel + LFG posts with threads (2h expiry) in a locked channel."""

import asyncio
import datetime as dt
import io
import os
import traceback
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands, tasks

import applications
import embeds
import giveaways
import modmail
import patchnotes
import permissions
import suggestions
import tags
import voicehub
import warframe_forums
from config import config, save
from modmail import MailCloseView, MailPanelView, mail_autocomplete
from suggestions import weapon_autocomplete
from views import (
    LfgControlView,
    LfgPanelView,
    RolePanelView,
    SetupMenuView,
    handle_lfg_command,
    handle_lfg_reaction,
    post_panels,
    refresh_lfg_messages,
    refresh_status,
    thread_expiry,
)
from watermark import apply_watermark

intents = discord.Intents.default()
intents.message_content = True  # needed to read "$close" inside threads
intents.members = True  # keep the member cache populated for modmail lookups
bot = commands.Bot(command_prefix=None, intents=intents)
tags.register(bot)
embeds.register(bot)
_status_task: asyncio.Task | None = None
_lfg_panels_posted = False
SERVER_TAG_ROLE_ID = 1573159476402462730  # given to members who display the server tag
# Slash option types that carry a snowflake: render them as mentions in the log.
_COMMAND_OPTION_MENTIONS = {6: "<@{}>", 7: "<#{}>", 8: "<@&{}>"}
_command_log_tasks: set[asyncio.Task] = set()


def command_details(data: dict) -> tuple[str, list[dict]]:
    """The full slash command name (with subcommands) and its leaf options."""
    name = data.get("name", "unknown")
    options = data.get("options") or []
    while options and options[0].get("type") in (1, 2):
        sub = options[0]
        name = f"{name} {sub['name']}"
        options = sub.get("options") or []
    return name, options


async def log_command(interaction: discord.Interaction) -> None:
    """Post who ran which command, where and when, with every parameter."""
    channel_id = config["command_log_channel_id"]
    if not channel_id:
        return
    try:
        channel = interaction.guild.get_channel(channel_id) if interaction.guild else None
        if channel is None:
            channel = bot.get_channel(channel_id)
        if channel is None:
            channel = await bot.fetch_channel(channel_id)
        name, options = command_details(interaction.data or {})
        embed = discord.Embed(
            title=f"/{name}"[:256],
            color=discord.Color.blurple(),
            timestamp=interaction.created_at,
        )
        embed.add_field(
            name="User",
            value=f"{interaction.user.mention} (`{interaction.user.id}`)",
            inline=True,
        )
        embed.add_field(
            name="Channel",
            value=getattr(interaction.channel, "mention", None) or "DMs",
            inline=True,
        )
        for option in options:
            value = option.get("value")
            if value is None:
                continue
            template = _COMMAND_OPTION_MENTIONS.get(option.get("type"))
            embed.add_field(
                name=option.get("name", "?")[:256],
                value=(template.format(value) if template else str(value))[:1024],
                inline=False,
            )
        await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
    except Exception as e:
        # Logging must never get in the way of the command itself.
        print(f"Command log failed: {e}")


async def log_commands(interaction: discord.Interaction) -> bool:
    """Global tree check: log every slash command use without delaying it."""
    if interaction.type == discord.InteractionType.application_command:
        task = asyncio.create_task(log_command(interaction))
        _command_log_tasks.add(task)
        task.add_done_callback(_command_log_tasks.discard)
    return True


bot.tree.interaction_check = log_commands


def get_token() -> str:
    token = os.environ.get("DISCORD_TOKEN")
    if token:
        return token
    env_path = Path(__file__).with_name(".env")
    if env_path.exists():
        for line in env_path.read_text(encoding="utf-8").splitlines():
            if line.startswith("DISCORD_TOKEN="):
                return line.split("=", 1)[1].strip().strip("\"'")
    raise SystemExit("Put DISCORD_TOKEN=your-token in the .env file next to main.py.")


async def ensure_panels(channel, guild) -> None:
    """Keep the panels that survived a restart; repost them only if they were deleted."""
    existing = []
    for key in ("panel_message_id", "lfg_message_id"):
        message = None
        if config[key]:
            try:
                message = await channel.fetch_message(config[key])
            except discord.HTTPException:
                message = None
        existing.append(message)
    if all(existing):
        return
    for message in existing:
        if message is not None:
            try:
                await message.delete()
            except discord.HTTPException:
                pass
    # The status embed belongs below the panels, so it's reposted along with them.
    if config["status_message_id"]:
        try:
            await (await channel.fetch_message(config["status_message_id"])).delete()
        except discord.HTTPException:
            pass
    config["status_message_id"] = None
    role_message, lfg_message = await post_panels(channel, guild)
    config["panel_message_id"] = role_message.id
    config["lfg_message_id"] = lfg_message.id
    save()


@bot.event
async def on_ready():
    global _lfg_panels_posted
    guild = bot.get_guild(config["guild_id"]) if config["guild_id"] else None
    channel = guild.get_channel(config["channel_id"]) if guild and config["channel_id"] else None
    # Persistent views must be registered after every restart or their buttons die.
    bot.add_view(MailCloseView())
    for mail_id in list(config["mails"]):
        bot.add_view(MailPanelView(mail_id))
    bot.add_view(LfgControlView())
    if guild is not None:
        bot.add_view(RolePanelView(guild))
        for panel_id, panel in config["button_panels"].items():
            roles = [
                role
                for rid in panel.get("role_ids", [])
                if (role := guild.get_role(rid)) is not None
            ]
            if roles:
                bot.add_view(
                    RolePanelView(guild, roles, custom_prefix=f"br_{panel_id}")
                )
    bot.add_view(LfgPanelView())
    bot.add_view(voicehub.VoiceControlView())
    applications.register_views(bot)
    giveaways.register(bot)
    suggestions.register(bot)
    try:
        await applications.refresh_panels(bot)
    except Exception as e:
        print(f"Application panel refresh failed: {e}")
    suggestions.schedule_board_refresh(bot)
    warframe_forums.schedule_sync(bot, refresh_all=True)
    presence = config["presence"]
    await bot.change_presence(
        activity=discord.Activity(
            type=discord.ActivityType[presence["type"]], name=presence["text"]
        )
    )
    if channel is None:
        print("LFG channel not configured — fill in config.json or run /setup.")
    else:
        if not _lfg_panels_posted:
            # Leave the channel alone on restart: existing LFG posts and their threads
            # stay, and the panels are only reposted when they're actually missing.
            _lfg_panels_posted = True
            try:
                await ensure_panels(channel, guild)
            except discord.Forbidden:
                print("Can't post panels in the LFG channel — check the bot's permissions there.")
        try:
            await refresh_status(channel)
        except Exception as e:
            # A bad world state response must not abort the rest of the startup.
            print(f"Initial world state refresh failed: {e}")
    try:
        if bot.guilds:
            for g in bot.guilds:
                bot.tree.copy_global_to(guild=g)
                synced = await bot.tree.sync(guild=g)
                print(f"sync returned: {[c.name for c in synced]}")
                registered = await bot.tree.fetch_commands(guild=g)
                print(f"fetch returned: {[c.name for c in registered]}")
        else:
            await bot.tree.sync()
    except discord.HTTPException as e:
        print(f"Command sync failed: {e}")
        print("The bot was probably invited without the 'applications.commands' scope — "
              "re-invite it with the URL from the README and restart.")
    if not expire_threads.is_running():
        expire_threads.start()
    if not check_modmail_closes.is_running():
        check_modmail_closes.start()
    if not giveaway_tick.is_running():
        giveaway_tick.start()
    if not tag_periodic_tick.is_running():
        tag_periodic_tick.start()
    if not patchnote_tick.is_running():
        patchnote_tick.start()
    if not server_tag_role.is_running():
        server_tag_role.start()
    global _status_task
    if _status_task is None or _status_task.done():
        _status_task = bot.loop.create_task(status_task())
    print(f"Logged in as {bot.user} (bot user id: {bot.user.id})")
    print(f"In {len(bot.guilds)} guild(s): {[f'{g.name} ({g.id})' for g in bot.guilds]}")


@tasks.loop(minutes=1)
async def expire_threads():
    """Delete LFG threads 2 hours after creation, or at their scheduled $close time."""
    guild = bot.get_guild(config["guild_id"])
    if guild is None:
        return
    channel = guild.get_channel(config["channel_id"])
    if channel is None:
        return
    now = dt.datetime.now(dt.timezone.utc)
    changed = False
    for thread_id in list(config["threads"]):
        entry = config["threads"][thread_id]
        if isinstance(entry, str):  # entries from older configs only had a timestamp
            entry = {"created": entry}
        delete_at = (
            dt.datetime.fromisoformat(entry["delete_at"]) if entry.get("delete_at") else None
        )
        due = (delete_at is not None and now >= delete_at) or now >= thread_expiry(entry)
        if not due:
            continue
        thread = channel.get_thread(int(thread_id))
        if thread is None:
            try:
                # guild.fetch_channel also resolves threads; channel.fetch_thread is not
                # available on older discord.py versions.
                thread = await guild.fetch_channel(int(thread_id))
            except discord.NotFound:
                thread = None
        if thread is not None:
            try:
                await thread.delete()
            except discord.NotFound:
                pass
            except discord.HTTPException:
                continue  # transient failure — keep the entry and retry next tick
        # The public post is dead once its thread is gone — clean it up as well.
        post_channel = guild.get_channel(entry.get("post_channel_id") or 0)
        if post_channel is not None and entry.get("post_message_id"):
            try:
                post = await post_channel.fetch_message(entry["post_message_id"])
                await post.delete()
            except discord.HTTPException:
                pass
        del config["threads"][thread_id]
        changed = True
    if changed:
        save()


@tasks.loop(minutes=1)
async def check_modmail_closes():
    """Close scheduled modmails when due (and warn their users 10 minutes before)."""
    await modmail.process_scheduled_closes(bot)


@tasks.loop(seconds=5)
async def giveaway_tick():
    """Batch giveaway entries, refresh their counts and end giveaways when due."""
    await giveaways.tick(bot)


@tasks.loop(seconds=1)
async def tag_periodic_tick():
    """Post active periodic tags when their interval is due."""
    await tags.periodic_tick(bot)


@tasks.loop(seconds=60)
async def patchnote_tick():
    """Check Warframe's patch-notes index for new posts."""
    await patchnotes.check(bot)


@tasks.loop(minutes=5)
async def server_tag_role():
    """Keep the server-tag role on members displaying the tag and off everyone else."""
    guild = bot.get_guild(config["guild_id"]) if config["guild_id"] else None
    if guild is None:
        return
    role = guild.get_role(SERVER_TAG_ROLE_ID)
    if role is None:
        return
    for member in guild.members:
        if member.bot:
            continue
        tagged = (
            member.primary_guild.id == guild.id
            and member.primary_guild.identity_enabled is True
        )
        if tagged == (role in member.roles):
            continue
        try:
            if tagged:
                await member.add_roles(role, reason="Displays the server tag")
            else:
                await member.remove_roles(role, reason="No longer displays the server tag")
        except discord.HTTPException:
            pass


async def status_task():
    """Refresh the status embed, then sleep until the next arbitration/cascade change."""
    while not bot.is_closed():
        try:
            guild = bot.get_guild(config["guild_id"])
            channel = guild.get_channel(config["channel_id"]) if guild else None
            if channel is None:
                await asyncio.sleep(60)  # not configured yet
                continue
            data = await refresh_status(channel)
            if data is None:
                await asyncio.sleep(60)  # fetch failed — retry soon
                continue
            # Wake just after the earliest expiry: the arbitration rolls over hourly and
            # the cascade flag flips when its mission expires. The 10-minute cap catches
            # cascades that appear while none is live.
            now = dt.datetime.now(dt.timezone.utc)
            wake_at = now + dt.timedelta(minutes=10)
            if data.get("arbitration"):
                wake_at = min(wake_at, data["arbitration"]["rotates_at"])
            if data.get("sp_cascade"):
                wake_at = min(wake_at, data["sp_cascade"]["expiry"])
            await asyncio.sleep(max(30, (wake_at - now).total_seconds() + 10))
        except Exception as e:
            # Never let a bad world state response kill the updater for good.
            print(f"World state updater failed: {e}")
            await asyncio.sleep(60)


@bot.event
async def on_message(message: discord.Message):
    """DM modmail, channel lockdown and the $close command inside LFG threads."""
    warframe_forums.handle_message(bot, message)
    if message.author.bot:
        return
    if message.guild is None:
        # An application in progress owns the DM until it's submitted or cancelled.
        if await applications.handle_dm(message):
            return
        await modmail.handle_dm(message, bot.get_guild(config["guild_id"]))
        return
    giveaways.handle_message(message)
    if message.channel.id == config["channel_id"] and isinstance(message.channel, discord.TextChannel):
        # The LFG channel only hosts the bot's panels and posts — delete everything else.
        try:
            await message.delete()
        except discord.HTTPException:
            pass
        return
    if (
        isinstance(message.channel, discord.Thread)
        and message.content.strip() == "$close"
        and str(message.channel.id) in config["threads"]
    ):
        thread_id = str(message.channel.id)
        entry = config["threads"][thread_id]
        if isinstance(entry, str):  # entries from older configs only had a timestamp
            entry = {"created": entry}
        if entry.get("delete_at"):
            return  # already scheduled for deletion
        if entry.get("host") is not None and message.author.id != entry["host"]:
            return  # only the thread owner can close it
        entry["delete_at"] = (
            dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=10)
        ).isoformat()
        config["threads"][thread_id] = entry
        save()
        await message.channel.send("🗑️ This thread will be deleted in 10 minutes.")
        await refresh_lfg_messages(bot, message.channel.id, entry)
        return
    if await handle_lfg_command(bot, message):
        return
    if str(message.channel.id) in config["mail_channels"]:
        await modmail.handle_staff(message)
        return
    await tags.handle_message(message)


@bot.event
async def on_raw_reaction_add(payload: discord.RawReactionActionEvent):
    """The LFG host marks a player by reacting ✅ to their message in the thread."""
    await handle_lfg_reaction(bot, payload, removed=False)


@bot.event
async def on_raw_reaction_remove(payload: discord.RawReactionActionEvent):
    """Removing the ✅ un-marks the player and gives the slot back."""
    await handle_lfg_reaction(bot, payload, removed=True)


@bot.event
async def on_voice_state_update(member, before, after):
    """Joining the hub voice channel creates a personal channel; empty ones are deleted."""
    await voicehub.handle_voice_state(member, before, after)


@bot.event
async def on_typing(channel, user, when):
    """Show the bot's typing indicator in the user's modmail channel while they type in DMs."""
    if isinstance(channel, discord.DMChannel):
        await modmail.handle_typing(bot, user)


@bot.event
async def on_member_remove(member):
    """Let staff know when a modmail's user leaves the server."""
    await modmail.handle_member_remove(member)


@bot.event
async def on_member_update(before: discord.Member, after: discord.Member):
    """Rebuild the suggestion leaderboard when a voter's roles change."""
    if (
        before.roles != after.roles
        and config["suggestion_role_weights"]
        and suggestions.member_has_votes(after.id)
    ):
        suggestions.schedule_board_refresh(bot)


@bot.event
async def on_thread_create(thread: discord.Thread):
    """Refresh a Warframe forum's navigation embed when a build thread appears."""
    warframe_forums.handle_thread_event(bot, thread, created=True)


@bot.event
async def on_thread_update(before: discord.Thread, after: discord.Thread):
    """Refresh navigation embeds when build tags, names or archive state change."""
    warframe_forums.handle_thread_update(bot, before, after)


@bot.event
async def on_thread_delete(thread: discord.Thread):
    """Refresh a Warframe forum's navigation embed when a build thread is deleted."""
    warframe_forums.handle_thread_event(bot, thread, deleted=True)


@bot.event
async def on_message_edit(before: discord.Message, after: discord.Message):
    """Keep Warframe navigation flavour text and reviewer mentions up to date."""
    warframe_forums.handle_message_edit(bot, before, after)


@bot.event
async def on_raw_message_edit(payload: discord.RawMessageUpdateEvent):
    """Catch edits to cached-out Warframe starter or last messages."""
    await warframe_forums.handle_raw_message_edit(bot, payload)


@bot.event
async def on_raw_message_delete(payload: discord.RawMessageDeleteEvent):
    """Refresh Warframe navigation when a starter or last message is deleted."""
    warframe_forums.handle_raw_message_delete(bot, payload)


@bot.event
async def on_guild_channel_update(before, after):
    """Keep generated Warframe forums synced to the source category's permissions."""
    warframe_forums.handle_channel_update(bot, before, after)


@bot.tree.command(name="setup", description="Open the bot setup panel")
@app_commands.describe(ephemeral="Only you can see the setup panel (default: yes)")
async def setup(interaction: discord.Interaction, ephemeral: bool = True):
    if not permissions.is_admin(interaction.user):
        await interaction.response.send_message(
            "You need the Administrator permission or the configured admin role to use this.",
            ephemeral=True,
        )
        return
    await interaction.response.send_message(
        "**Setup** — what do you want to configure?",
        view=SetupMenuView(interaction.guild),
        ephemeral=ephemeral,
    )


@bot.tree.command(name="warframe", description="Link to a Warframe's build forum")
@app_commands.describe(
    warframe="Warframe name",
    public="Show the link to everyone (default: no, only you can see it)",
)
@app_commands.autocomplete(warframe=warframe_forums.warframe_autocomplete)
async def warframe(
    interaction: discord.Interaction, warframe: str, public: bool = False
) -> None:
    resolved = warframe_forums.resolve_warframe_forum(warframe)
    if resolved is None:
        await interaction.response.send_message(
            "That Warframe doesn't have a forum yet.", ephemeral=True
        )
        return
    name, forum_id = resolved
    await interaction.response.send_message(
        f"**{name}** — <#{forum_id}>", ephemeral=not public
    )


@bot.tree.command(name="suggestion", description="Vote for a weapon")
@app_commands.describe(weapon="Weapon to vote for")
@app_commands.autocomplete(weapon=weapon_autocomplete)
async def suggestion(interaction: discord.Interaction, weapon: str) -> None:
    resolved = suggestions.resolve_weapon(weapon)
    if resolved is None:
        await interaction.response.send_message(
            "That weapon isn't on the list — pick one from the autocomplete.", ephemeral=True
        )
        return
    key, entry = resolved
    display = entry["display"]
    channel = (
        interaction.guild.get_channel(config["suggestion_channel_id"])
        if interaction.guild is not None and config["suggestion_channel_id"]
        else None
    )
    if channel is None:
        await interaction.response.send_message(
            "Suggestions aren't configured yet. Ask an admin to run `/setup`.", ephemeral=True
        )
        return
    status = suggestions.cast_vote(key, interaction.user.id)
    if status == "done":
        await interaction.response.send_message(
            f"**{display}** has already been done.", ephemeral=True
        )
        return
    if status == "duplicate":
        await interaction.response.send_message(
            f"You've already voted for **{display}**.", ephemeral=True
        )
        return
    suggestions.schedule_board_refresh(interaction.client)
    await interaction.response.send_message(f"✅ Voted for **{display}**.", ephemeral=True)


@bot.tree.command(name="done", description="Mark a weapon suggestion as done")
@app_commands.describe(weapon="Weapon to mark as done")
@app_commands.autocomplete(weapon=weapon_autocomplete)
async def done(interaction: discord.Interaction, weapon: str) -> None:
    if not suggestions.can_mark_done(interaction.user):
        await interaction.response.send_message(
            "You need the configured /done role or Administrator permission to use this.",
            ephemeral=True,
        )
        return
    resolved = suggestions.resolve_weapon(weapon)
    if resolved is None:
        await interaction.response.send_message(
            "That weapon isn't on the list — pick one from the autocomplete.", ephemeral=True
        )
        return
    key, entry = resolved
    display = entry["display"]
    if not suggestions.mark_done(key):
        await interaction.response.send_message(
            f"**{display}** is already marked as done.", ephemeral=True
        )
        return
    suggestions.schedule_board_refresh(interaction.client)
    await interaction.response.send_message(f"✅ Marked **{display}** as done.", ephemeral=True)


@bot.tree.command(
    name="watermark", description="Preview an image with the server invite watermark"
)
@app_commands.describe(image="Image to add the disclaimer to")
async def watermark(interaction: discord.Interaction, image: discord.Attachment) -> None:
    if not (image.content_type or "").startswith("image/"):
        await interaction.response.send_message("Attach an image file.", ephemeral=True)
        return
    # Decoding and re-encoding a large screenshot can take a moment.
    await interaction.response.defer()
    try:
        data = await asyncio.to_thread(apply_watermark, await image.read())
    except OSError as e:
        await interaction.followup.send(f"Couldn't process that image: {e}", ephemeral=True)
        return
    await interaction.followup.send(
        file=discord.File(io.BytesIO(data), "watermarked.png")
    )


@bot.tree.command(name="openthread", description="Open a mail with a user")
@app_commands.describe(
    userid="ID of the user to contact",
    mail="Name of the mail to open (default: the only mail)",
    ephemeral="Only you can see the result (default: yes)",
)
@app_commands.autocomplete(mail=mail_autocomplete)
async def openthread(
    interaction: discord.Interaction,
    userid: str,
    mail: str | None = None,
    ephemeral: bool = True,
) -> None:
    moderator = interaction.user if isinstance(interaction.user, discord.Member) else None
    if interaction.guild is None or moderator is None or not modmail.is_moderator(moderator):
        await interaction.response.send_message(
            "Only moderators can open a mail.", ephemeral=True
        )
        return
    if mail is None:
        if len(config["mails"]) != 1:
            names = ", ".join(m["name"] for m in config["mails"].values()) or "none configured"
            await interaction.response.send_message(
                f"Pick a mail: {names}.", ephemeral=ephemeral
            )
            return
        mail_id, mail_data = next(iter(config["mails"].items()))
    else:
        found = modmail.find_mail_by_name(mail)
        if found is None:
            names = ", ".join(m["name"] for m in config["mails"].values()) or "none configured"
            await interaction.response.send_message(
                f"There's no mail called `{mail}`. Mails: {names}.", ephemeral=ephemeral
            )
            return
        mail_id, mail_data = found
    try:
        target_id = int(userid.strip())
    except ValueError:
        await interaction.response.send_message(
            "That isn't a valid user ID.", ephemeral=ephemeral
        )
        return
    await interaction.response.defer(ephemeral=ephemeral)
    guild = interaction.guild
    target = guild.get_member(target_id)
    if target is None:
        try:
            target = await guild.fetch_member(target_id)
        except discord.NotFound:
            target = None
        except discord.HTTPException:
            await interaction.followup.send(
                "Couldn't look that user up — try again.", ephemeral=ephemeral
            )
            return
    if target is None:
        await interaction.followup.send(
            "That user isn't in the server.", ephemeral=ephemeral
        )
        return
    channel, created = await modmail.ensure_mail_channel(guild, target, mail_id)
    if channel is None:
        await interaction.followup.send(
            "Mail isn't configured yet. Ask an admin to run `/setup`.",
            ephemeral=ephemeral,
        )
        return
    if created:
        # A staff-initiated mail shouldn't ping the mail's ping roles.
        await modmail.announce_new_channel(channel, target, mail_id, ping=False)
    try:
        await target.send(
            "A moderator would like to speak with you. "
            "Reply to this DM and your message will reach the staff team."
        )
        dm_note = ""
    except discord.HTTPException:
        dm_note = "\nCouldn't DM them — they may have DMs closed."
    if created:
        result = f"Opened **{mail_data['name']}** with {target.name} ({target.id}): {channel.mention}"
    else:
        result = f"**{mail_data['name']}** with {target.name} ({target.id}) is already open: {channel.mention}"
    await interaction.followup.send(result + dm_note, ephemeral=ephemeral)


@bot.tree.command(name="presence", description="Change what the bot is doing (its presence)")
@app_commands.describe(
    text="What the bot should be shown doing",
    activity="Activity type (default: Watching)",
)
@app_commands.choices(
    activity=[
        app_commands.Choice(name="Playing", value="playing"),
        app_commands.Choice(name="Watching", value="watching"),
        app_commands.Choice(name="Listening", value="listening"),
        app_commands.Choice(name="Competing", value="competing"),
    ]
)
async def presence(
    interaction: discord.Interaction,
    text: str,
    activity: app_commands.Choice[str] | None = None,
) -> None:
    if not permissions.is_admin(interaction.user):
        await interaction.response.send_message(
            "You need the Administrator permission or the configured admin role to use this.",
            ephemeral=True,
        )
        return
    kind = activity.value if activity is not None else "watching"
    text = text.strip()[:128]
    if not text:
        await interaction.response.send_message(
            "Give the bot something to show.", ephemeral=True
        )
        return
    config["presence"] = {"type": kind, "text": text}
    save()
    await bot.change_presence(
        activity=discord.Activity(type=discord.ActivityType[kind], name=text)
    )
    await interaction.response.send_message(
        f"Presence set to **{kind.capitalize()} {text}**.", ephemeral=True
    )


@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error):
    traceback.print_exception(type(error), error, error.__traceback__)
    message = f"Something went wrong: {error}"
    if not interaction.response.is_done():
        await interaction.response.send_message(message, ephemeral=True)
    else:
        await interaction.followup.send(message, ephemeral=True)


if __name__ == "__main__":
    bot.run(get_token())
