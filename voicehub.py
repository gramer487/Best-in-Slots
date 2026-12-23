"""Voice hub: joining the hub channel creates a personal channel with an owner panel."""

from __future__ import annotations

import discord

from config import config, save
from permissions import AdminOnlyView

PANEL_TEXT = (
    "**Voice controls** — only the channel owner can use these buttons. "
    "Moderators can always join."
)


def _mod_role(guild: discord.Guild) -> discord.Role | None:
    """The role that is immune to blacklists, or None if it was deleted or never set."""
    if not config["vc_mod_role_id"]:
        return None
    return guild.get_role(config["vc_mod_role_id"])


async def _allow_voice(channel: discord.VoiceChannel, target) -> None:
    """Give a member or role view and connect access to the channel."""
    overwrite = channel.overwrites_for(target)
    overwrite.view_channel = True
    overwrite.connect = True
    await channel.set_permissions(target, overwrite=overwrite)


def _is_valid_log_channel(channel) -> bool:
    if isinstance(channel, discord.TextChannel):
        return True
    return isinstance(channel, discord.Thread) and isinstance(
        channel.parent, discord.ForumChannel
    )


async def _resolve_log_channel(guild: discord.Guild, channel_id: int | None):
    if not channel_id:
        return None
    channel = guild.get_channel_or_thread(channel_id)
    if channel is None:
        try:
            channel = await guild.fetch_channel(channel_id)
        except discord.HTTPException:
            return None
    return channel if _is_valid_log_channel(channel) else None


async def _log(channel: discord.VoiceChannel, entry: dict, text: str) -> None:
    """Append an event to the channel's log embed, editing the same message each time."""
    log_channel = await _resolve_log_channel(channel.guild, config["vc_log_channel_id"])
    if log_channel is None:
        return
    if isinstance(log_channel, discord.Thread) and log_channel.archived:
        try:
            await log_channel.edit(archived=False)
        except discord.HTTPException as e:
            print(f"Couldn't unarchive the voice log thread: {e}")
            return
    events = entry.setdefault("log", [])
    events.append(text)
    embed = discord.Embed(
        title=f"Voice channel — {channel.name}"[:256],
        description="\n".join(events)[-4096:],
        color=discord.Color.blurple(),
    )
    message = None
    if entry.get("log_message_id"):
        try:
            message = await log_channel.fetch_message(entry["log_message_id"])
        except discord.HTTPException:
            message = None
    try:
        if message is None:
            message = await log_channel.send(embed=embed)
            entry["log_message_id"] = message.id
        else:
            await message.edit(embed=embed)
    except discord.HTTPException as e:
        print(f"Couldn't write to the voice log channel: {e}")
    save()


async def _control_target(
    interaction: discord.Interaction,
) -> tuple[discord.VoiceChannel, dict] | None:
    """The voice channel and its entry, if the caller owns it."""
    channel = interaction.channel
    entry = config["voice_channels"].get(str(channel.id)) if channel is not None else None
    if not isinstance(channel, discord.VoiceChannel) or entry is None:
        await interaction.response.send_message(
            "This control panel is no longer active.", ephemeral=True
        )
        return None
    if interaction.user.id != entry["owner_id"]:
        await interaction.response.send_message(
            "Only the channel owner can use these buttons.", ephemeral=True
        )
        return None
    return channel, entry


async def _blacklist_all(
    interaction: discord.Interaction,
    channel: discord.VoiceChannel,
    entry: dict,
) -> str:
    everyone = channel.guild.default_role
    overwrite = channel.overwrites_for(everyone)
    overwrite.connect = False
    try:
        await channel.set_permissions(everyone, overwrite=overwrite)
    except discord.HTTPException as e:
        return f"Couldn't lock the channel: {e}"
    failed = []
    exempt = [channel.guild.get_member(entry["owner_id"]), _mod_role(channel.guild)]
    for target in exempt:
        if target is None:
            continue
        try:
            await _allow_voice(channel, target)
        except discord.HTTPException:
            failed.append(target.name)
    await _log(
        channel,
        entry,
        f"{interaction.user} ({interaction.user.id}) blacklisted everyone from {channel.mention}.",
    )
    note = f" Couldn't exempt {', '.join(failed)}." if failed else ""
    return f"Blacklisted everyone from {channel.mention}.{note}"


async def _whitelist_all(
    interaction: discord.Interaction,
    channel: discord.VoiceChannel,
    entry: dict,
) -> str:
    everyone = channel.guild.default_role
    overwrite = channel.overwrites_for(everyone)
    overwrite.connect = None
    try:
        await channel.set_permissions(everyone, overwrite=overwrite)
    except discord.HTTPException as e:
        return f"Couldn't unlock the channel: {e}"
    await _log(
        channel,
        entry,
        f"{interaction.user} ({interaction.user.id}) removed the blanket blacklist "
        f"on {channel.mention}.",
    )
    return f"Removed the blanket blacklist on {channel.mention}."


async def _blacklist_user(
    interaction: discord.Interaction,
    channel: discord.VoiceChannel,
    entry: dict,
    member: discord.Member,
) -> str:
    if member.id == entry["owner_id"]:
        return "You can't blacklist yourself."
    if member.bot:
        return "Bots can't be blacklisted."
    role = _mod_role(channel.guild)
    if role is not None and role in member.roles:
        return f"{member.mention} has {role.mention} and can always join."
    overwrite = channel.overwrites_for(member)
    overwrite.connect = False
    try:
        await channel.set_permissions(member, overwrite=overwrite)
    except discord.HTTPException as e:
        return f"Couldn't blacklist {member.mention}: {e}"
    note = ""
    if member in channel.members:
        try:
            await member.move_to(None)
        except discord.HTTPException:
            note = " I couldn't move them out of the channel."
    await _log(
        channel,
        entry,
        f"{interaction.user} ({interaction.user.id}) blacklisted {member} ({member.id}) "
        f"from {channel.mention}.",
    )
    return f"Blacklisted {member.mention} from {channel.mention}.{note}"


async def _whitelist_user(
    interaction: discord.Interaction,
    channel: discord.VoiceChannel,
    entry: dict,
    member: discord.Member,
) -> str:
    try:
        await _allow_voice(channel, member)
    except discord.HTTPException as e:
        return f"Couldn't whitelist {member.mention}: {e}"
    await _log(
        channel,
        entry,
        f"{interaction.user} ({interaction.user.id}) whitelisted {member} ({member.id}) "
        f"in {channel.mention}.",
    )
    return f"Whitelisted {member.mention} — they can join {channel.mention} even when it's locked."


async def _transfer_owner(
    interaction: discord.Interaction,
    channel: discord.VoiceChannel,
    entry: dict,
    member: discord.Member,
) -> str:
    if member.id == entry["owner_id"]:
        return "You already own this channel."
    if member.bot:
        return "Bots can't own a channel."
    try:
        await _allow_voice(channel, member)
    except discord.HTTPException as e:
        return f"Couldn't transfer ownership: {e}"
    note = ""
    old_owner = channel.guild.get_member(entry["owner_id"]) or discord.Object(
        id=entry["owner_id"]
    )
    try:
        await channel.set_permissions(old_owner, overwrite=None)
    except discord.HTTPException:
        note = " I couldn't remove the old owner's channel permissions."
    entry["owner_id"] = member.id
    save()
    await _log(
        channel,
        entry,
        f"{interaction.user} ({interaction.user.id}) transferred ownership of "
        f"{channel.mention} to {member} ({member.id}).",
    )
    return f"{member.mention} now owns {channel.mention} and controls the panel.{note}"


async def _sync_mod_role(
    guild: discord.Guild, role: discord.Role, old_role_id: int | None
) -> int:
    """Move the immune role onto active created channels; returns the failure count."""
    old_role = (
        guild.get_role(old_role_id)
        if old_role_id and old_role_id != role.id
        else None
    )
    failures = 0
    for channel_id in list(config["voice_channels"]):
        channel = guild.get_channel(int(channel_id))
        if not isinstance(channel, discord.VoiceChannel):
            continue
        try:
            await _allow_voice(channel, role)
        except discord.HTTPException:
            failures += 1
            continue
        if old_role is None or old_role not in channel.overwrites:
            continue
        cleared = channel.overwrites_for(old_role)
        cleared.view_channel = None
        cleared.connect = None
        try:
            if cleared.is_empty():
                await channel.set_permissions(old_role, overwrite=None)
            else:
                await channel.set_permissions(old_role, overwrite=cleared)
        except discord.HTTPException:
            failures += 1
    return failures


class SetLimitModal(discord.ui.Modal, title="Set user limit"):
    limit_input = discord.ui.TextInput(
        label="User limit",
        placeholder="0 removes the limit",
        max_length=2,
    )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        target = await _control_target(interaction)
        if target is None:
            return
        channel, entry = target
        try:
            limit = int(str(self.limit_input.value).strip())
        except ValueError:
            limit = -1
        if not 0 <= limit <= 99:
            await interaction.response.send_message(
                "Enter a number from 0 to 99 (0 removes the limit).", ephemeral=True
            )
            return
        await interaction.response.defer()
        try:
            await channel.edit(user_limit=limit)
        except discord.HTTPException as e:
            await interaction.followup.send(
                f"Couldn't set the limit: {e}", ephemeral=True
            )
            return
        await _log(
            channel,
            entry,
            f"{interaction.user} ({interaction.user.id}) "
            + (
                f"removed the user limit of {channel.mention}."
                if limit == 0
                else f"set the user limit of {channel.mention} to {limit}."
            ),
        )
        await interaction.followup.send(
            "User limit removed." if limit == 0 else f"User limit set to {limit}.",
            ephemeral=True,
        )


class RenameModal(discord.ui.Modal, title="Rename voice channel"):
    name_input = discord.ui.TextInput(label="New name", max_length=100)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        target = await _control_target(interaction)
        if target is None:
            return
        channel, entry = target
        name = str(self.name_input.value).strip()
        if not name:
            await interaction.response.send_message(
                "Enter a name for the channel.", ephemeral=True
            )
            return
        await interaction.response.defer()
        try:
            channel = await channel.edit(name=name)
        except discord.HTTPException as e:
            await interaction.followup.send(
                f"Couldn't rename the channel: {e}", ephemeral=True
            )
            return
        await _log(
            channel,
            entry,
            f"{interaction.user} ({interaction.user.id}) "
            f"renamed {channel.mention} to **{name}**.",
        )
        await interaction.followup.send(f"Renamed the channel to **{name}**.", ephemeral=True)


class StatusModal(discord.ui.Modal, title="Set voice channel status"):
    status_input = discord.ui.TextInput(
        label="Status",
        style=discord.TextStyle.paragraph,
        max_length=500,
        required=False,
        placeholder="Leave empty to clear the status",
    )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        target = await _control_target(interaction)
        if target is None:
            return
        channel, entry = target
        status = str(self.status_input.value).strip() or None
        await interaction.response.defer()
        try:
            await channel.edit(status=status)
        except discord.HTTPException as e:
            await interaction.followup.send(
                f"Couldn't set the status: {e}", ephemeral=True
            )
            return
        if status is None:
            await _log(
                channel,
                entry,
                f"{interaction.user} ({interaction.user.id}) "
                f"cleared the status of {channel.mention}.",
            )
            await interaction.followup.send("Status cleared.", ephemeral=True)
        else:
            await _log(
                channel,
                entry,
                f"{interaction.user} ({interaction.user.id}) "
                f"set the status of {channel.mention}: {status}",
            )
            await interaction.followup.send("Status set.", ephemeral=True)


class UserPickerView(discord.ui.View):
    """Ephemeral member picker for the blacklist, whitelist and transfer actions."""

    def __init__(self, action: str):
        super().__init__(timeout=120)
        self.action = action
        self.select = discord.ui.UserSelect(
            placeholder="Pick a member", min_values=1, max_values=1
        )
        self.select.callback = self._picked
        self.add_item(self.select)

    async def _picked(self, interaction: discord.Interaction) -> None:
        target = await _control_target(interaction)
        if target is None:
            return
        channel, entry = target
        picked = self.select.values[0] if self.select.values else None
        if not isinstance(picked, discord.Member):
            await interaction.response.send_message(
                "Pick a member of this server.", ephemeral=True
            )
            return
        await interaction.response.defer()
        if self.action == "blacklist":
            text = await _blacklist_user(interaction, channel, entry, picked)
        elif self.action == "whitelist":
            text = await _whitelist_user(interaction, channel, entry, picked)
        else:
            text = await _transfer_owner(interaction, channel, entry, picked)
        await interaction.edit_original_response(content=text, view=None)


class VoiceControlView(discord.ui.View):
    """Owner-only controls posted in every created voice channel's text chat."""

    def __init__(self):
        super().__init__(timeout=None)

    async def _pick(self, interaction: discord.Interaction, action: str, prompt: str) -> None:
        if await _control_target(interaction) is None:
            return
        await interaction.response.send_message(
            prompt, view=UserPickerView(action), ephemeral=True
        )

    @discord.ui.button(
        label="Blacklist all", style=discord.ButtonStyle.danger, custom_id="vc:blacklist_all", row=0
    )
    async def blacklist_all(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        target = await _control_target(interaction)
        if target is None:
            return
        channel, entry = target
        await interaction.response.defer()
        text = await _blacklist_all(interaction, channel, entry)
        await interaction.followup.send(text, ephemeral=True)

    @discord.ui.button(
        label="Whitelist all", style=discord.ButtonStyle.success, custom_id="vc:whitelist_all", row=0
    )
    async def whitelist_all(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        target = await _control_target(interaction)
        if target is None:
            return
        channel, entry = target
        await interaction.response.defer()
        text = await _whitelist_all(interaction, channel, entry)
        await interaction.followup.send(text, ephemeral=True)

    @discord.ui.button(
        label="Blacklist user", style=discord.ButtonStyle.danger, custom_id="vc:blacklist_user", row=0
    )
    async def blacklist_user(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await self._pick(interaction, "blacklist", "Pick the member to blacklist.")

    @discord.ui.button(
        label="Whitelist user", style=discord.ButtonStyle.success, custom_id="vc:whitelist_user", row=0
    )
    async def whitelist_user(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await self._pick(interaction, "whitelist", "Pick the member to whitelist.")

    @discord.ui.button(
        label="Transfer owner", style=discord.ButtonStyle.blurple, custom_id="vc:transfer", row=1
    )
    async def transfer(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._pick(
            interaction,
            "transfer",
            "Pick the member who should own this channel instead.",
        )

    @discord.ui.button(label="Rename", style=discord.ButtonStyle.blurple, custom_id="vc:rename", row=1)
    async def rename(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if await _control_target(interaction) is None:
            return
        await interaction.response.send_modal(RenameModal())

    @discord.ui.button(label="Status", style=discord.ButtonStyle.grey, custom_id="vc:status", row=1)
    async def status(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if await _control_target(interaction) is None:
            return
        await interaction.response.send_modal(StatusModal())

    @discord.ui.button(label="User limit", style=discord.ButtonStyle.grey, custom_id="vc:limit", row=1)
    async def limit(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if await _control_target(interaction) is None:
            return
        await interaction.response.send_modal(SetLimitModal())


async def _create_channel(member: discord.Member, hub: discord.VoiceChannel) -> None:
    guild = member.guild
    overwrites = dict(hub.overwrites)
    overwrites[member] = discord.PermissionOverwrite(view_channel=True, connect=True)
    mod_role = _mod_role(guild)
    if mod_role is not None:
        mod_overwrite = overwrites.get(mod_role, discord.PermissionOverwrite())
        mod_overwrite.view_channel = True
        mod_overwrite.connect = True
        overwrites[mod_role] = mod_overwrite
    if guild.me is not None:
        # The bot must keep seeing and managing the channel after it is locked.
        overwrites[guild.me] = discord.PermissionOverwrite(
            view_channel=True,
            send_messages=True,
            manage_channels=True,
            manage_roles=True,
        )
    try:
        channel = await guild.create_voice_channel(
            name=f"{member.display_name}'s voice chat"[:100],
            category=hub.category,
            overwrites=overwrites,
        )
    except discord.HTTPException as e:
        print(f"Couldn't create a voice channel for {member}: {e}")
        return
    entry = {
        "owner_id": member.id,
        "panel_message_id": None,
        "log_message_id": None,
    }
    # Track the channel before moving its owner so the empty-channel cleanup works
    # even if they leave straight away.
    config["voice_channels"][str(channel.id)] = entry
    try:
        panel = await channel.send(PANEL_TEXT, view=VoiceControlView())
        entry["panel_message_id"] = panel.id
    except discord.HTTPException as e:
        print(f"Couldn't post the control panel in {channel}: {e}")
    save()
    try:
        await member.move_to(channel)
    except discord.HTTPException as e:
        print(f"Couldn't move {member} into their voice channel: {e}")
        if not channel.members:
            config["voice_channels"].pop(str(channel.id), None)
            save()
            try:
                await channel.delete()
            except discord.HTTPException:
                pass
        return
    await _log(
        channel,
        entry,
        f"{member} ({member.id}) created {channel.mention} ({channel.id}).",
    )


async def _cleanup(channel: discord.VoiceChannel, member: discord.Member) -> None:
    """Delete a created channel once its last member leaves."""
    if str(channel.id) not in config["voice_channels"]:
        return
    if any(existing.id != member.id for existing in channel.members):
        return
    config["voice_channels"].pop(str(channel.id), None)
    save()
    try:
        await channel.delete()
    except discord.HTTPException as e:
        print(f"Couldn't delete the empty voice channel {channel}: {e}")


async def handle_voice_state(
    member: discord.Member,
    before: discord.VoiceState,
    after: discord.VoiceState,
) -> None:
    """Create a channel for hub joiners; delete created channels once empty."""
    if member.bot:
        return
    hub_id = config["vc_hub_channel_id"]
    if (
        hub_id
        and after.channel is not None
        and after.channel.id == hub_id
        and before.channel != after.channel
    ):
        hub = member.guild.get_channel(hub_id)
        if isinstance(hub, discord.VoiceChannel):
            await _create_channel(member, hub)
    if (
        before.channel is not None
        and before.channel != after.channel
        and str(before.channel.id) in config["voice_channels"]
    ):
        await _cleanup(before.channel, member)


class LogChannelIdModal(discord.ui.Modal, title="Set log channel by ID"):
    channel_id = discord.ui.TextInput(
        label="Channel ID",
        placeholder="e.g. 123456789012345678",
        max_length=25,
    )

    def __init__(self, setup: VoiceSetupView):
        super().__init__()
        self.setup = setup

    async def on_submit(self, interaction: discord.Interaction) -> None:
        raw = self.channel_id.value.strip()
        try:
            channel_id = int(raw)
        except ValueError:
            await interaction.response.send_message(
                "That doesn't look like a channel ID.", ephemeral=True
            )
            return
        guild = interaction.guild
        channel = guild.get_channel_or_thread(channel_id)
        if channel is None:
            try:
                channel = await guild.fetch_channel(channel_id)
            except discord.HTTPException:
                await interaction.response.send_message(
                    "I can't find a channel with that ID.", ephemeral=True
                )
                return
        if not _is_valid_log_channel(channel):
            await interaction.response.send_message(
                "That channel isn't a text channel or a forum thread.", ephemeral=True
            )
            return
        self.setup.log_override = channel
        self.setup.log_select.default_values = []
        self.setup.log_select.placeholder = f"Log channel set by ID: {channel.name}"[:150]
        await interaction.response.edit_message(view=self.setup)


class VoiceSetupView(AdminOnlyView):
    """Setup page: the hub voice channel, an optional log and the blacklist-immune role."""

    def __init__(self, guild: discord.Guild):
        super().__init__(timeout=300)
        self.log_override: discord.TextChannel | None = None
        hub_default = (
            [guild.get_channel(config["vc_hub_channel_id"])]
            if config["vc_hub_channel_id"] and guild.get_channel(config["vc_hub_channel_id"])
            else []
        )
        self.hub_select = discord.ui.ChannelSelect(
            placeholder="Voice channel that creates personal channels",
            channel_types=[discord.ChannelType.voice],
            min_values=1,
            max_values=1,
            row=0,
            default_values=hub_default,
        )
        existing_log = (
            guild.get_channel_or_thread(config["vc_log_channel_id"])
            if config["vc_log_channel_id"]
            else None
        )
        log_default = [existing_log] if _is_valid_log_channel(existing_log) else []
        self.log_select = discord.ui.ChannelSelect(
            placeholder="Text channel or forum thread for voice logs (optional)",
            channel_types=[discord.ChannelType.text, discord.ChannelType.public_thread],
            min_values=0,
            max_values=1,
            row=1,
            default_values=log_default,
        )
        mod_default = (
            [guild.get_role(config["vc_mod_role_id"])]
            if config["vc_mod_role_id"] and guild.get_role(config["vc_mod_role_id"])
            else []
        )
        self.mod_select = discord.ui.RoleSelect(
            placeholder="Role that can always join, even when blacklisted",
            min_values=1,
            max_values=1,
            row=2,
            default_values=mod_default,
        )
        self.hub_select.callback = self._ack
        self.mod_select.callback = self._ack
        self.log_select.callback = self._on_log_select
        for select in (self.hub_select, self.log_select, self.mod_select):
            self.add_item(select)

    async def _ack(self, interaction: discord.Interaction) -> None:
        # Selects are only read when "Save" is pressed — just acknowledge the pick.
        await interaction.response.defer()

    async def _on_log_select(self, interaction: discord.Interaction) -> None:
        self.log_override = None
        await interaction.response.defer()

    @discord.ui.button(label="Set log channel by ID", style=discord.ButtonStyle.blurple, row=4)
    async def log_by_id(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(LogChannelIdModal(self))

    @discord.ui.button(label="← Back", style=discord.ButtonStyle.grey, row=3)
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        from views import SetupMenuView

        await interaction.response.edit_message(
            content="**Setup** — what do you want to configure?",
            view=SetupMenuView(interaction.guild),
        )

    @discord.ui.button(label="Save voice setup", style=discord.ButtonStyle.green, row=3)
    async def save(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        guild = interaction.guild
        hubs = self.hub_select.values or self.hub_select.default_values
        if not hubs:
            await interaction.response.send_message(
                "Pick the hub voice channel first.", ephemeral=True
            )
            return
        hub = guild.get_channel(hubs[0].id)
        if not isinstance(hub, discord.VoiceChannel):
            await interaction.response.send_message(
                "That voice channel doesn't exist anymore.", ephemeral=True
            )
            return
        roles = self.mod_select.values or self.mod_select.default_values
        if not roles:
            await interaction.response.send_message(
                "Pick the role that can always join voice channels.", ephemeral=True
            )
            return
        role = guild.get_role(roles[0].id)
        if role is None:
            await interaction.response.send_message(
                "That role doesn't exist anymore.", ephemeral=True
            )
            return
        if self.log_override is not None:
            log_channel = self.log_override
        else:
            logs = self.log_select.values or self.log_select.default_values
            if logs:
                log_channel = await _resolve_log_channel(guild, logs[0].id)
                if log_channel is None:
                    await interaction.response.send_message(
                        "That log channel doesn't exist or isn't a text channel or forum thread.",
                        ephemeral=True,
                    )
                    return
            else:
                log_channel = await _resolve_log_channel(
                    guild, config["vc_log_channel_id"]
                )
        old_role_id = config["vc_mod_role_id"]
        config["vc_hub_channel_id"] = hub.id
        config["vc_log_channel_id"] = log_channel.id if log_channel else None
        config["vc_mod_role_id"] = role.id
        save()
        await interaction.response.defer()
        failures = await _sync_mod_role(guild, role, old_role_id)
        await interaction.edit_original_response(
            content=f"**Voice setup** — hub: {hub.mention}; "
            f"logs: {log_channel.mention if log_channel else 'off'}; "
            f"mod role: {role.mention}."
            + (f" Couldn't update {failures} active channel(s)." if failures else ""),
            view=self,
        )
