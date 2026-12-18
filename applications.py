"""Applications: setup pages, Apply panels, the DM question flow and reviewer decisions."""

from __future__ import annotations

import asyncio
import copy
import datetime as dt
import uuid

import discord

import modmail
from config import config, save
from permissions import AdminOnlyView

APPLY_PREFIX = "apply:"
REVIEW_APPROVE_ID = "application_approve"
REVIEW_DENY_ID = "application_deny"
THREAD_ARCHIVE = 10080  # 7 days, Discord's maximum
SESSION_TIMEOUT = dt.timedelta(minutes=30)
WARN_BEFORE = dt.timedelta(minutes=10)
MAX_CHOICES = 25

# user_id -> live DM session (not persisted; a restart drops half-filled applications)
_sessions: dict[int, dict] = {}


def _cancel_timer(session: dict) -> None:
    timer = session.get("timer")
    if timer is not None and not timer.done():
        timer.cancel()


def _drop_session(user_id: int) -> None:
    session = _sessions.pop(user_id, None)
    if session is not None:
        _cancel_timer(session)


def _restart_timer(user: discord.abc.User, session: dict) -> None:
    """Restart the inactivity timeout: warn at 10 minutes left, expire at 30."""
    _cancel_timer(session)
    session["updated"] = dt.datetime.now(dt.timezone.utc)
    session["timer"] = asyncio.create_task(_session_timer(user, session))


async def _session_timer(user: discord.abc.User, session: dict) -> None:
    try:
        await asyncio.sleep((SESSION_TIMEOUT - WARN_BEFORE).total_seconds())
        if _sessions.get(user.id) is not session:
            return
        try:
            await user.send("You have 10 minutes left before this application times out.")
        except discord.HTTPException:
            pass
        await asyncio.sleep(WARN_BEFORE.total_seconds())
    except asyncio.CancelledError:
        return
    if _sessions.get(user.id) is not session:
        return
    _sessions.pop(user.id, None)
    session["timer"] = None
    try:
        await user.send("This application timed out. Press Apply to start again.")
    except discord.HTTPException:
        pass


# --------------------------------------------------------------------------- data helpers


def build_panel_embed(app: dict) -> discord.Embed:
    embed = discord.Embed(
        title=app["title"][:256],
        description=app["description"][:4096],
        color=discord.Color(0xEFCC62),
    )
    embed.set_footer(text="Press Apply to start")
    return embed


def _pack_embeds(
    title: str, description: str, fields: list[tuple[str, str]], color: discord.Color
) -> list[discord.Embed]:
    """Split fields across embeds so nothing exceeds Discord's per-embed limits."""
    title = (title or "Application")[:256]
    description = (description or "")[:4096]
    embeds = [discord.Embed(title=title, description=description or None, color=color)]
    used = len(description)
    for name, value in fields:
        name = (" ".join((name or "Question").split()) or "Question")[:256]
        value = (value or "—")[:1024]
        cost = len(name) + len(value)
        current = embeds[-1]
        if len(current.fields) >= 25 or (current.fields and used + cost > 5500):
            current = discord.Embed(title=f"{title} (cont.)"[:256], color=color)
            embeds.append(current)
            used = 0
        current.add_field(name=name, value=value, inline=False)
        used += cost
    if len(embeds) > 10:
        embeds = embeds[:10]
        last = embeds[-1]
        if len(last.fields) >= 25:
            last.remove_field(24)
        last.add_field(name="Truncated", value="Too many answers to show in full.", inline=False)
    return embeds


def build_submission_embeds(sub: dict) -> list[discord.Embed]:
    status = sub.get("status", "pending")
    if status == "approved":
        status_text = f"Approved by {sub.get('reviewer_name', 'a moderator')}"
        color = discord.Color.green()
    elif status == "denied":
        status_text = f"Denied by {sub.get('reviewer_name', 'a moderator')}"
        color = discord.Color.red()
    else:
        status_text = "Pending review"
        color = discord.Color.blurple()
    fields = [
        ("Applicant", f"{sub.get('user_name', 'Unknown')} ({sub['user_id']})"),
        ("Status", status_text),
    ]
    if status == "denied":
        fields.append(("Reason", sub.get("deny_reason") or "No reason was given."))
    for index, (question, answer) in enumerate(sub["answers"], 1):
        fields.append((f"{index}. {question}", answer))
    return _pack_embeds(sub.get("title", "Application"), sub.get("description", ""), fields, color)


def application_details(guild: discord.Guild, app_id: str, app: dict) -> str:
    role = guild.get_role(app["min_role_id"]) if app.get("min_role_id") else None
    approval_roles = [guild.get_role(rid) for rid in app.get("approval_role_ids", [])]
    approval_text = ", ".join(role.name for role in approval_roles if role) or "none"
    lines = [
        f"**{app['title']}** (`{app_id}`)",
        f"**Required role:** {role.name if role else 'missing'}",
        f"**Roles given on approval:** {approval_text}",
        f"**Description:** {app['description']}",
        "**Questions:**",
    ]
    for index, question in enumerate(app["questions"], 1):
        if question["options"]:
            lines.append(f"{index}. [choice] {question['text']} — {', '.join(question['options'])}")
        else:
            lines.append(f"{index}. [text] {question['text']}")
    return "\n".join(lines)[:2000]


def parse_options(raw: str) -> tuple[list[str] | None, str | None]:
    """Turn the modal's one-per-line choices into select options (or an error message)."""
    options = [line.strip() for line in raw.splitlines() if line.strip()]
    if not options:
        return None, None
    if len(options) < 2:
        return None, "A multiple-choice question needs at least two choices (one per line)."
    if len(options) > MAX_CHOICES:
        return None, f"A question can have at most {MAX_CHOICES} choices."
    if any(len(option) > 100 for option in options):
        return None, "Each choice must be 100 characters or fewer."
    if len(set(options)) != len(options):
        return None, "Choices must be unique."
    return options, None


def _thread_name(title: str, user: discord.abc.User) -> str:
    name = f"{title} - {user.name}".strip()
    return name[:100] or "Application"


def _chunks(text: str, limit: int):
    while text:
        if len(text) <= limit:
            yield text
            return
        cut = text.rfind("\n", 0, limit)
        if cut <= 0:
            cut = limit
        yield text[:cut]
        text = text[cut:].lstrip("\n")


# --------------------------------------------------------------------------- DM question flow


async def _send_question(user: discord.abc.User, session: dict) -> None:
    question = session["questions"][session["index"]]
    total = len(session["questions"])
    header = (
        f"**{session['title']}** — question {session['index'] + 1} of {total}\n{question['text']}"
    )
    if question["options"]:
        session["state"] = "choice"
        await user.send(header, view=ChoiceView(user, session, question["options"]))
    else:
        session["state"] = "text"
        await user.send(header + "\n\nReply with your answer. Type `cancel` to stop.")


async def _send_confirmation(user: discord.abc.User, session: dict) -> None:
    lines = [f"**{session['title']}**", "", "Review your answers:"]
    for index, (question, answer) in enumerate(
        zip(session["questions"], session["answers"]), 1
    ):
        lines.append(f"\n**{index}. {question['text']}**\n{answer}")
    for chunk in _chunks("\n".join(lines), 1900):
        await user.send(chunk)
    await user.send(
        "Send this application to the moderators?", view=ApplicationConfirmView(user, session)
    )


async def _advance(user: discord.abc.User, session: dict) -> None:
    # Block a second DM that arrives while the next question is being sent.
    session["state"] = "processing"
    session["index"] += 1
    try:
        if session["index"] >= len(session["questions"]):
            session["state"] = "confirm"
            await _send_confirmation(user, session)
        else:
            await _send_question(user, session)
    except discord.HTTPException:
        # The user closed DMs mid-application — drop it rather than stay stuck.
        _drop_session(user.id)
        return
    _restart_timer(user, session)


async def handle_dm(message: discord.Message) -> bool:
    """Consume a DM that is part of an application. Returns True when it was handled."""
    session = _sessions.get(message.author.id)
    if session is None:
        return False
    content = message.content.strip()
    if content.lower() == "cancel":
        _drop_session(message.author.id)
        await message.channel.send("Application cancelled.")
        return True
    if any(
        (attachment.content_type or "").startswith("image/")
        for attachment in message.attachments
    ):
        await message.channel.send(
            "Please send a link to the image instead — attachments can't be included "
            "in applications."
        )
        return True
    if session["state"] == "text":
        if not content:
            await message.channel.send("Please send a text answer, or type `cancel` to stop.")
            return True
        session["answers"].append(content[:2000])
        await _advance(message.author, session)
        return True
    if session["state"] == "choice":
        await message.channel.send(
            "Please pick one of the options above, or type `cancel` to stop."
        )
        return True
    if session["state"] == "confirm":
        await message.channel.send("Press Confirm or Cancel above, or type `cancel` to stop.")
        return True
    if session["state"] == "processing":
        # A message raced the one we're already handling — ignore it.
        return True
    return True


class ChoiceView(discord.ui.View):
    """Dropdown for one multiple-choice question in DMs."""

    def __init__(self, user: discord.abc.User, session: dict, options: list[str]):
        super().__init__(timeout=None)
        self.user = user
        self.session = session
        self.index = session["index"]
        select = discord.ui.Select(
            placeholder="Choose an answer",
            options=[discord.SelectOption(label=o[:100], value=o[:100]) for o in options],
            min_values=1,
            max_values=1,
        )
        select.callback = self._chosen
        self.add_item(select)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user.id:
            await interaction.response.send_message(
                "This isn't your application.", ephemeral=True
            )
            return False
        return True

    async def _chosen(self, interaction: discord.Interaction) -> None:
        session = _sessions.get(self.user.id)
        if (
            session is None
            or session is not self.session
            or session.get("index") != self.index
            or session.get("state") != "choice"
        ):
            await interaction.response.send_message(
                "This question is no longer active.", ephemeral=True
            )
            return
        answer = interaction.data["values"][0]
        session["answers"].append(answer)
        await interaction.response.edit_message(
            content=f"{interaction.message.content or ''}\n\n**Your answer:** {answer}",
            view=None,
        )
        await _advance(self.user, session)


class ApplicationConfirmView(discord.ui.View):
    """Final Confirm / Cancel prompt in DMs."""

    def __init__(self, user: discord.abc.User, session: dict):
        super().__init__(timeout=None)
        self.user = user
        self.session = session

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user.id:
            await interaction.response.send_message(
                "This isn't your application.", ephemeral=True
            )
            return False
        return True

    @discord.ui.button(label="Confirm", style=discord.ButtonStyle.green)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        session = _sessions.get(self.user.id)
        if session is not self.session or session.get("state") != "confirm":
            await interaction.response.send_message(
                "This application is no longer active.", ephemeral=True
            )
            return
        app = config["applications"].get(session["app_id"])
        guild = (
            interaction.client.get_guild(config["guild_id"]) if config["guild_id"] else None
        )
        # Apps created before per-app channels fall back to the old global one.
        channel_id = (
            app.get("review_channel_id") or config["applications_review_channel_id"]
        ) if app else None
        channel = guild.get_channel(channel_id) if guild and channel_id else None
        if app is None or guild is None or channel is None:
            _drop_session(self.user.id)
            await interaction.response.edit_message(
                content="This application can't be submitted right now — contact the staff directly.",
                view=None,
            )
            return
        # Reserve the session so a double click or a Cancel can't race the submission.
        session["state"] = "processing"
        await interaction.response.defer()
        submission = {
            "app_id": session["app_id"],
            "title": session["title"],
            "description": session["description"],
            "user_id": self.user.id,
            "user_name": self.user.name,
            "answers": [
                [question["text"], answer]
                for question, answer in zip(session["questions"], session["answers"])
            ],
            "status": "pending",
            "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            "review_channel_id": channel.id,
        }
        embeds = build_submission_embeds(submission)
        ping_role_ids = [
            role_id
            for role_id in app.get("ping_role_ids", [])
            if guild.get_role(role_id) is not None
        ]
        ping = " ".join(f"<@&{role_id}>" for role_id in ping_role_ids) or None
        try:
            message = await channel.send(
                content=ping,
                embeds=embeds,
                view=ApplicationReviewView(),
                allowed_mentions=discord.AllowedMentions(
                    everyone=False,
                    roles=[discord.Object(id=role_id) for role_id in ping_role_ids],
                ),
            )
        except discord.HTTPException:
            _drop_session(self.user.id)
            await interaction.message.edit(
                content="I couldn't submit your application — please contact the staff directly.",
                view=None,
            )
            return
        thread = None
        try:
            thread = await message.create_thread(
                name=_thread_name(session["title"], self.user),
                auto_archive_duration=THREAD_ARCHIVE,
            )
            thread_message = await thread.send(embeds=embeds)
        except discord.HTTPException:
            if thread is not None:
                try:
                    await thread.delete()
                except discord.HTTPException:
                    pass
            try:
                await message.delete()
            except discord.HTTPException:
                pass
            _drop_session(self.user.id)
            await interaction.message.edit(
                content="I couldn't submit your application — please contact the staff directly.",
                view=None,
            )
            return
        try:
            # Keep the submission embed visible at the top of the thread.
            await thread_message.pin()
        except discord.HTTPException:
            pass
        submission["channel_message_id"] = message.id
        submission["thread_id"] = thread.id
        submission["thread_message_id"] = thread_message.id
        config["application_submissions"][str(thread.id)] = submission
        save()
        _drop_session(self.user.id)
        for sent in (message, thread_message):
            for emoji in ("✅", "❌"):
                try:
                    await sent.add_reaction(emoji)
                except discord.HTTPException:
                    pass
        await interaction.message.edit(
            content="Application submitted. The staff will review it.", view=None
        )

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.grey)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        session = _sessions.get(self.user.id)
        if session is not self.session or session.get("state") != "confirm":
            await interaction.response.send_message(
                "This application is no longer active.", ephemeral=True
            )
            return
        _drop_session(self.user.id)
        await interaction.response.edit_message(content="Application cancelled.", view=None)


# --------------------------------------------------------------------------- apply panel


class ApplicationApplyView(discord.ui.View):
    """The Apply button under one application's public embed."""

    def __init__(self, app_id: str):
        super().__init__(timeout=None)
        self.app_id = app_id
        button = discord.ui.Button(
            label="Apply", style=discord.ButtonStyle.green, custom_id=f"{APPLY_PREFIX}{app_id}"
        )
        button.callback = self._apply
        self.add_item(button)

    async def _apply(self, interaction: discord.Interaction) -> None:
        app = config["applications"].get(self.app_id)
        if app is None:
            await interaction.response.send_message(
                "This application is no longer available.", ephemeral=True
            )
            return
        member = interaction.user
        if not isinstance(member, discord.Member) or interaction.guild is None:
            await interaction.response.send_message("Apply from inside the server.", ephemeral=True)
            return
        role_id = app.get("min_role_id")
        if role_id and not any(role.id == role_id for role in member.roles):
            role = interaction.guild.get_role(role_id)
            await interaction.response.send_message(
                f"You need the **{role.name if role else 'required'}** role to apply.",
                ephemeral=True,
            )
            return
        if not app.get("questions"):
            await interaction.response.send_message(
                "This application has no questions yet — ask an admin to finish setting it up.",
                ephemeral=True,
            )
            return
        existing = _sessions.get(member.id)
        now = dt.datetime.now(dt.timezone.utc)
        if existing is not None:
            if now - existing["updated"] < SESSION_TIMEOUT:
                await interaction.response.send_message(
                    "You're already filling out an application — check your DMs. "
                    "Type `cancel` there to stop.",
                    ephemeral=True,
                )
                return
            _drop_session(member.id)
        # Reserve before deferring so a double click can't start two sessions.
        session = {
            "app_id": self.app_id,
            "title": app["title"],
            "description": app["description"],
            "questions": copy.deepcopy(app["questions"]),
            "index": 0,
            "answers": [],
            "state": "text",
            "updated": now,
        }
        _sessions[member.id] = session
        _restart_timer(member, session)
        await interaction.response.defer(ephemeral=True)
        try:
            await _send_question(member, session)
        except discord.HTTPException:
            _drop_session(member.id)
            await interaction.followup.send(
                "I couldn't DM you — open your DMs to server members and try again.",
                ephemeral=True,
            )
            return
        await interaction.followup.send("Check your DMs to answer the questions.", ephemeral=True)


# --------------------------------------------------------------------------- review


class ApplicationReviewView(discord.ui.View):
    """Approve / Deny buttons on submission embeds (persistent, custom_id routed)."""

    @staticmethod
    def _can_review(member: discord.Member) -> bool:
        """Administrators and the reviewer role from setup; modmail moderators until one is set."""
        role_id = config["applications_reviewer_role_id"]
        if role_id is None:
            return modmail.is_moderator(member)
        if member.guild_permissions.administrator:
            return True
        return any(role.id == role_id for role in member.roles)

    def __init__(self, disabled: bool = False):
        super().__init__(timeout=None)
        for label, style, emoji, custom_id, approved in (
            ("Approve", discord.ButtonStyle.success, "✅", REVIEW_APPROVE_ID, True),
            ("Deny", discord.ButtonStyle.danger, "❌", REVIEW_DENY_ID, False),
        ):
            button = discord.ui.Button(
                label=label, style=style, emoji=emoji, custom_id=custom_id, disabled=disabled
            )
            button.callback = self._make_callback(approved)
            self.add_item(button)

    def _make_callback(self, approved: bool):
        async def callback(interaction: discord.Interaction) -> None:
            await self._decide(interaction, approved)

        return callback

    async def _check_reviewer(self, interaction: discord.Interaction) -> bool:
        if (
            isinstance(interaction.user, discord.Member)
            and interaction.guild is not None
            and self._can_review(interaction.user)
        ):
            return True
        await interaction.response.send_message(
            "Only the reviewer role can approve or deny applications.", ephemeral=True
        )
        return False

    async def _decide(self, interaction: discord.Interaction, approved: bool) -> None:
        if not await self._check_reviewer(interaction):
            return
        submission = _find_submission(interaction.message.id)
        if submission is None:
            await interaction.response.send_message(
                "This application is no longer active.", ephemeral=True
            )
            return
        if submission.get("status", "pending") != "pending":
            await interaction.response.send_message(
                "This application has already been decided.", ephemeral=True
            )
            return
        if not approved:
            # Denials carry a reason to the applicant — collect it before deciding.
            await interaction.response.send_modal(DenyReasonModal(self, submission))
            return
        await self._finalize(interaction, submission, approved=True)

    async def _finalize(
        self,
        interaction: discord.Interaction,
        submission: dict,
        approved: bool,
        reason: str = "",
    ) -> None:
        if not await self._check_reviewer(interaction):
            return
        if submission.get("status", "pending") != "pending":
            await interaction.response.send_message(
                "This application has already been decided.", ephemeral=True
            )
            return
        word = "approved" if approved else "denied"
        await interaction.response.send_message(f"Application {word}.", ephemeral=True)
        submission["status"] = "approved" if approved else "denied"
        submission["reviewer_id"] = interaction.user.id
        submission["reviewer_name"] = interaction.user.display_name
        if not approved:
            submission["deny_reason"] = reason
        save()
        guild = interaction.guild
        if approved:
            await _apply_approval_roles(guild, submission, interaction)
            await _log_approval(guild, submission)
        embeds = build_submission_embeds(submission)
        thread = guild.get_channel(int(submission["thread_id"]))
        if thread is None:
            try:
                thread = await guild.fetch_channel(int(submission["thread_id"]))
            except discord.HTTPException:
                thread = None
        channel = guild.get_channel(submission["review_channel_id"])
        if channel is None:
            try:
                channel = await guild.fetch_channel(submission["review_channel_id"])
            except discord.HTTPException:
                channel = None
        # The in-thread copy is the lasting record; the post in the review channel is
        # removed so decided applications don't pile up. Deleting the message a thread
        # was started from only orphans the thread — it stays archived with its messages.
        record_updated = False
        if thread is not None:
            try:
                message = await thread.fetch_message(submission["thread_message_id"])
                await message.edit(embeds=embeds, view=None)
                record_updated = True
            except discord.HTTPException:
                pass
        if channel is not None:
            try:
                message = await channel.fetch_message(submission["channel_message_id"])
                if record_updated:
                    await message.delete()
                else:
                    # No usable thread copy — keep the decision visible here instead.
                    await message.edit(embeds=embeds, view=ApplicationReviewView(disabled=True))
            except discord.HTTPException:
                pass
        dm_failed = False
        try:
            applicant = interaction.client.get_user(submission["user_id"])
            if applicant is None:
                applicant = await interaction.client.fetch_user(submission["user_id"])
            dm = f"Your application for **{submission['title']}** was {word}."
            if not approved:
                dm += f"\n\n**Reason from staff:** {reason or 'No reason was given.'}"
            await applicant.send(dm)
        except discord.HTTPException:
            dm_failed = True
        if dm_failed and thread is not None:
            try:
                await thread.send("Couldn't DM the applicant about the decision.")
            except discord.HTTPException:
                pass
        if thread is not None:
            try:
                await thread.edit(archived=True, locked=True)
            except discord.HTTPException:
                await interaction.followup.send(
                    "The decision was saved but I couldn't close the thread — "
                    "check my Manage Threads permission.",
                    ephemeral=True,
                )


class DenyReasonModal(discord.ui.Modal, title="Deny application"):
    """Collects the reason DMed to the applicant, without naming the reviewer."""

    def __init__(self, view: ApplicationReviewView, submission: dict):
        super().__init__()
        self.view = view
        self.submission = submission
        self.reason_input = discord.ui.TextInput(
            label="Reason (sent to the applicant)",
            style=discord.TextStyle.paragraph,
            max_length=1000,
            required=True,
            placeholder="Sent anonymously as 'from staff'.",
        )
        self.add_item(self.reason_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.view._finalize(
            interaction,
            self.submission,
            approved=False,
            reason=self.reason_input.value.strip(),
        )


def _find_submission(message_id: int) -> dict | None:
    for submission in config["application_submissions"].values():
        if message_id in (
            submission.get("channel_message_id"),
            submission.get("thread_message_id"),
        ):
            return submission
    return None


async def _apply_approval_roles(
    guild: discord.Guild, submission: dict, interaction: discord.Interaction
) -> None:
    """Give the applicant the roles configured on the app, reporting anything that failed."""
    app = config["applications"].get(submission.get("app_id", ""))
    role_ids = app.get("approval_role_ids", []) if app else []
    roles = [
        role
        for role in (guild.get_role(role_id) for role_id in role_ids)
        if role is not None and not role.is_default() and not role.managed
    ]
    if not roles:
        return
    member = guild.get_member(submission["user_id"])
    if member is None:
        try:
            member = await guild.fetch_member(submission["user_id"])
        except discord.HTTPException:
            member = None
    if member is None:
        note = "The applicant has left the server, so the approval roles weren't given."
    else:
        try:
            await member.add_roles(
                *roles, reason=f"Application approved: {submission['title']}"
            )
            return
        except discord.HTTPException:
            note = (
                "The application was approved but I couldn't give the approval roles — "
                "check my Manage Roles permission and role position."
            )
    try:
        await interaction.followup.send(note, ephemeral=True)
    except discord.HTTPException:
        pass


async def _log_approval(guild: discord.Guild, submission: dict) -> None:
    """Post an approved application to the approval log, linked to its thread."""
    channel_id = config["applications_log_channel_id"]
    channel = guild.get_channel(channel_id) if channel_id else None
    if channel is None:
        return
    thread_url = f"https://discord.com/channels/{guild.id}/{submission['thread_id']}"
    applicant = submission.get("user_name", "Unknown")
    embed = discord.Embed(
        title=submission["title"][:256],
        url=thread_url,
        description=(
            f"Applicant: [{applicant}]({thread_url})\n"
            f"Approved by <@{submission['reviewer_id']}>"
        ),
        color=discord.Color.green(),
        timestamp=dt.datetime.now(dt.timezone.utc),
    )
    try:
        await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
    except discord.HTTPException:
        pass


def register_views(bot: discord.Client) -> None:
    """Re-attach persistent views after every restart."""
    bot.add_view(ApplicationReviewView())
    for app_id in config["applications"]:
        bot.add_view(ApplicationApplyView(app_id))


async def refresh_panels(bot: discord.Client) -> None:
    """Edit the stored Apply panels so they pick up panel layout changes on restart."""
    guild = bot.get_guild(config["guild_id"]) if config["guild_id"] else None
    channel = (
        guild.get_channel(config["applications_post_channel_id"])
        if guild and config["applications_post_channel_id"]
        else None
    )
    if channel is None:
        return
    for app in config["applications"].values():
        if not app.get("panel_message_id"):
            continue
        try:
            message = await channel.fetch_message(app["panel_message_id"])
            await message.edit(embed=build_panel_embed(app))
        except discord.HTTPException:
            continue


# --------------------------------------------------------------------------- /setup pages


class ApplicationsSetupView(AdminOnlyView):
    """Applications setup: panel channel, reviewer role, create and manage apps."""

    def __init__(self, guild: discord.Guild):
        super().__init__(timeout=1800)
        self.guild = guild
        post_default = (
            [guild.get_channel(config["applications_post_channel_id"])]
            if config["applications_post_channel_id"]
            and guild.get_channel(config["applications_post_channel_id"])
            else []
        )
        self.post_select = discord.ui.ChannelSelect(
            placeholder="Post channel (Apply panels)",
            channel_types=[discord.ChannelType.text],
            min_values=1,
            max_values=1,
            row=0,
            default_values=post_default,
        )
        reviewer_default = (
            [guild.get_role(config["applications_reviewer_role_id"])]
            if config["applications_reviewer_role_id"]
            and guild.get_role(config["applications_reviewer_role_id"])
            else []
        )
        self.reviewer_select = discord.ui.RoleSelect(
            placeholder="Role that can approve or deny",
            min_values=1,
            max_values=1,
            row=1,
            default_values=reviewer_default,
        )
        log_default = (
            [guild.get_channel(config["applications_log_channel_id"])]
            if config["applications_log_channel_id"]
            and guild.get_channel(config["applications_log_channel_id"])
            else []
        )
        self.log_select = discord.ui.ChannelSelect(
            placeholder="Channel that logs approved applications",
            channel_types=[discord.ChannelType.text],
            min_values=0,
            max_values=1,
            row=2,
            default_values=log_default,
        )
        for select in (self.post_select, self.reviewer_select, self.log_select):
            select.callback = self._ack
            self.add_item(select)
        for label, style, callback in (
            ("Save setup", discord.ButtonStyle.green, self._save),
            ("Create application", discord.ButtonStyle.blurple, self._create),
            ("Manage applications", discord.ButtonStyle.grey, self._manage),
            ("← Back", discord.ButtonStyle.grey, self._back),
        ):
            button = discord.ui.Button(label=label, style=style, row=3)
            button.callback = callback
            self.add_item(button)

    async def _ack(self, interaction: discord.Interaction) -> None:
        # Selects are read on Save — just acknowledge the pick.
        await interaction.response.defer()

    async def _save(self, interaction: discord.Interaction) -> None:
        posts = self.post_select.values or self.post_select.default_values
        reviewers = self.reviewer_select.values or self.reviewer_select.default_values
        logs = self.log_select.values or self.log_select.default_values
        if not posts or not reviewers:
            await interaction.response.send_message(
                "Pick the post channel and the reviewer role first.", ephemeral=True
            )
            return
        post = self.guild.get_channel(posts[0].id)
        reviewer = self.guild.get_role(reviewers[0].id)
        log = self.guild.get_channel(logs[0].id) if logs else None
        if post is None or reviewer is None or (logs and log is None):
            await interaction.response.send_message(
                "Something picked here no longer exists — pick it again.", ephemeral=True
            )
            return
        await interaction.response.defer()
        old_post_id = config["applications_post_channel_id"]
        config["applications_post_channel_id"] = post.id
        config["applications_reviewer_role_id"] = reviewer.id
        config["applications_log_channel_id"] = log.id if log else None
        save()
        note = ""
        if old_post_id != post.id and config["applications"]:
            old_channel = self.guild.get_channel(old_post_id) if old_post_id else None
            for app_id, app in list(config["applications"].items()):
                old_message = None
                if old_channel is not None and app.get("panel_message_id"):
                    try:
                        old_message = await old_channel.fetch_message(app["panel_message_id"])
                    except discord.HTTPException:
                        old_message = None
                try:
                    await _post_panel(post, app_id, app)
                except discord.HTTPException:
                    note = "\nSome panels couldn't be posted — check my permissions."
                    break
                if old_message is not None:
                    try:
                        await old_message.delete()
                    except discord.HTTPException:
                        pass
            save()
        log_note = f" Approvals log to {log.mention}." if log else " Approval logging is off."
        await interaction.edit_original_response(
            content=(
                f"Saved. Panels post in {post.mention}, reviewed with {reviewer.name}."
                f"{log_note}{note}"
            ),
            view=ApplicationsSetupView(self.guild),
        )

    async def _create(self, interaction: discord.Interaction) -> None:
        post = (
            self.guild.get_channel(config["applications_post_channel_id"])
            if config["applications_post_channel_id"]
            else None
        )
        if post is None:
            await interaction.response.send_message(
                "Save the setup first.", ephemeral=True
            )
            return
        builder = ApplicationBuilderView(self.guild)
        await interaction.response.edit_message(content=builder.summary(), view=builder)

    async def _manage(self, interaction: discord.Interaction) -> None:
        if not config["applications"]:
            await interaction.response.send_message(
                "There are no applications yet — create one first.", ephemeral=True
            )
            return
        await interaction.response.edit_message(
            content="**Manage applications** — pick one to edit or remove.",
            view=ManageApplicationsView(self.guild),
        )

    async def _back(self, interaction: discord.Interaction) -> None:
        from views import SetupMenuView

        await interaction.response.edit_message(
            content="**Setup** — what do you want to configure?",
            view=SetupMenuView(self.guild),
        )


class ApplicationBuilderView(AdminOnlyView):
    """Create/edit draft held in memory until Save."""

    def __init__(self, guild: discord.Guild, existing: tuple[str, dict] | None = None):
        super().__init__(timeout=1800)
        self.guild = guild
        self.app_id: str | None = None
        if existing is None:
            self.title = ""
            self.description = ""
            self.min_role_id: int | None = None
            # New apps start at the old global channel, when one was configured before.
            self.review_channel_id: int | None = config["applications_review_channel_id"]
            self.ping_role_ids: list[int] = []
            self.approval_role_ids: list[int] = []
            self.questions: list[dict] = []
        else:
            self.app_id, app = existing
            self.title = app["title"]
            self.description = app["description"]
            self.min_role_id = app.get("min_role_id")
            self.review_channel_id = (
                app.get("review_channel_id") or config["applications_review_channel_id"]
            )
            self.ping_role_ids = list(app.get("ping_role_ids", []))
            self.approval_role_ids = list(app.get("approval_role_ids", []))
            self.questions = copy.deepcopy(app["questions"])
        channel_default = (
            [guild.get_channel(self.review_channel_id)]
            if self.review_channel_id and guild.get_channel(self.review_channel_id)
            else []
        )
        self.channel_select = discord.ui.ChannelSelect(
            placeholder="Channel that receives submissions",
            channel_types=[discord.ChannelType.text],
            min_values=1,
            max_values=1,
            row=0,
            default_values=channel_default,
        )
        self.channel_select.callback = self._channel_chosen
        self.add_item(self.channel_select)
        role_default = (
            [guild.get_role(self.min_role_id)]
            if self.min_role_id and guild.get_role(self.min_role_id)
            else []
        )
        self.role_select = discord.ui.RoleSelect(
            placeholder="Role required to apply",
            min_values=1,
            max_values=1,
            row=1,
            default_values=role_default,
        )
        self.role_select.callback = self._role_chosen
        self.add_item(self.role_select)
        ping_default = [
            role
            for role in (guild.get_role(rid) for rid in self.ping_role_ids)
            if role is not None
        ][:25]
        self.ping_select = discord.ui.RoleSelect(
            placeholder="Roles to ping when a submission arrives",
            min_values=0,
            max_values=25,
            row=2,
            default_values=ping_default,
        )
        self.ping_select.callback = self._ping_roles_chosen
        self.add_item(self.ping_select)
        approval_default = [
            role
            for role in (guild.get_role(rid) for rid in self.approval_role_ids)
            if role is not None
        ][:25]
        self.approval_select = discord.ui.RoleSelect(
            placeholder="Roles to give when approved",
            min_values=0,
            max_values=25,
            row=3,
            default_values=approval_default,
        )
        self.approval_select.callback = self._approval_roles_chosen
        self.add_item(self.approval_select)
        for label, style, callback in (
            ("Title & description", discord.ButtonStyle.blurple, self._metadata),
            ("Add question", discord.ButtonStyle.green, self._add_question),
            ("Edit / remove question", discord.ButtonStyle.green, self._edit_question),
            ("Save application", discord.ButtonStyle.green, self._save),
            ("Cancel", discord.ButtonStyle.grey, self._cancel),
        ):
            button = discord.ui.Button(label=label, style=style, row=4)
            button.callback = callback
            self.add_item(button)
            if label == "Edit / remove question":
                self.edit_button = button
        self.edit_button.disabled = not self.questions

    def summary(self) -> str:
        role = self.guild.get_role(self.min_role_id) if self.min_role_id else None
        channel = (
            self.guild.get_channel(self.review_channel_id)
            if self.review_channel_id
            else None
        )
        ping_roles = [self.guild.get_role(rid) for rid in self.ping_role_ids]
        ping_text = ", ".join(role.name for role in ping_roles if role) or "*none*"
        approval_roles = [self.guild.get_role(rid) for rid in self.approval_role_ids]
        approval_text = ", ".join(role.name for role in approval_roles if role) or "*none*"
        lines = [
            f"**{'Edit' if self.app_id else 'New'} application**",
            f"**Title:** {self.title or '*not set*'}",
            f"**Required role:** {role.name if role else '*not set*'}",
            f"**Submission channel:** {channel.mention if channel else '*not set*'}",
            f"**Ping roles:** {ping_text}",
            f"**Roles given on approval:** {approval_text}",
            f"**Description:** {self.description or '*not set*'}",
            "**Questions:**",
        ]
        if not self.questions:
            lines.append("*none yet — add at least one*")
        for index, question in enumerate(self.questions, 1):
            if question["options"]:
                lines.append(
                    f"{index}. [choice] {question['text']} — {', '.join(question['options'])}"
                )
            else:
                lines.append(f"{index}. [text] {question['text']}")
        return "\n".join(lines)[:2000]

    async def _channel_chosen(self, interaction: discord.Interaction) -> None:
        channels = self.channel_select.values
        if channels:
            self.review_channel_id = channels[0].id
        await interaction.response.edit_message(content=self.summary(), view=self)

    async def _role_chosen(self, interaction: discord.Interaction) -> None:
        roles = self.role_select.values
        if roles:
            self.min_role_id = roles[0].id
        await interaction.response.edit_message(content=self.summary(), view=self)

    async def _ping_roles_chosen(self, interaction: discord.Interaction) -> None:
        self.ping_role_ids = [role.id for role in self.ping_select.values]
        await interaction.response.edit_message(content=self.summary(), view=self)

    async def _approval_roles_chosen(self, interaction: discord.Interaction) -> None:
        self.approval_role_ids = [role.id for role in self.approval_select.values]
        await interaction.response.edit_message(content=self.summary(), view=self)

    async def _metadata(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(MetadataModal(self))

    async def _add_question(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(QuestionModal(self))

    async def _edit_question(self, interaction: discord.Interaction) -> None:
        if not self.questions:
            await interaction.response.send_message(
                "There are no questions to edit.", ephemeral=True
            )
            return
        await interaction.response.send_modal(EditQuestionModal(self))

    async def _cancel(self, interaction: discord.Interaction) -> None:
        await interaction.response.edit_message(
            content="Application changes discarded.", view=ApplicationsSetupView(self.guild)
        )

    async def _save(self, interaction: discord.Interaction) -> None:
        title = self.title.strip()
        description = self.description.strip()
        if not title or not description:
            await interaction.response.send_message(
                "Set a title and a description first.", ephemeral=True
            )
            return
        if self.min_role_id is None or self.guild.get_role(self.min_role_id) is None:
            await interaction.response.send_message(
                "Pick the role required to apply.", ephemeral=True
            )
            return
        if not self.questions:
            await interaction.response.send_message(
                "Add at least one question.", ephemeral=True
            )
            return
        review_channel = (
            self.guild.get_channel(self.review_channel_id)
            if self.review_channel_id
            else None
        )
        if review_channel is None:
            await interaction.response.send_message(
                "Pick the channel that receives submissions.", ephemeral=True
            )
            return
        post = (
            self.guild.get_channel(config["applications_post_channel_id"])
            if config["applications_post_channel_id"]
            else None
        )
        if post is None:
            await interaction.response.send_message(
                "The post channel is missing — save the setup again.", ephemeral=True
            )
            return
        await interaction.response.defer()
        if self.app_id is None:
            app_id = uuid.uuid4().hex[:8]
            app = {
                "title": title,
                "description": description,
                "min_role_id": self.min_role_id,
                "review_channel_id": review_channel.id,
                "ping_role_ids": list(self.ping_role_ids),
                "approval_role_ids": list(self.approval_role_ids),
                "questions": copy.deepcopy(self.questions),
                "panel_message_id": None,
            }
            config["applications"][app_id] = app
            save()
            try:
                await _post_panel(post, app_id, app)
            except discord.HTTPException:
                config["applications"].pop(app_id, None)
                save()
                await interaction.edit_original_response(
                    content=(
                        "Couldn't post the application panel — check my permissions in "
                        "that channel."
                    ),
                    view=ApplicationsSetupView(self.guild),
                )
                return
            interaction.client.add_view(ApplicationApplyView(app_id))
            save()
            await interaction.edit_original_response(
                content=f"Application **{title[:100]}** created.",
                view=ApplicationsSetupView(self.guild),
            )
            return
        app = config["applications"].get(self.app_id)
        if app is None:
            await interaction.edit_original_response(
                content="That application no longer exists.",
                view=ApplicationsSetupView(self.guild),
            )
            return
        app.update(
            {
                "title": title,
                "description": description,
                "min_role_id": self.min_role_id,
                "review_channel_id": review_channel.id,
                "ping_role_ids": list(self.ping_role_ids),
                "approval_role_ids": list(self.approval_role_ids),
                "questions": copy.deepcopy(self.questions),
            }
        )
        save()
        note = ""
        if app.get("panel_message_id"):
            try:
                message = await post.fetch_message(app["panel_message_id"])
                await message.edit(embed=build_panel_embed(app))
            except discord.NotFound:
                try:
                    await _post_panel(post, self.app_id, app)
                    save()
                except discord.HTTPException:
                    note = "\nThe panel couldn't be reposted — check my permissions."
            except discord.HTTPException:
                note = "\nThe panel couldn't be updated — check my permissions."
        else:
            try:
                await _post_panel(post, self.app_id, app)
                save()
            except discord.HTTPException:
                note = "\nThe panel couldn't be posted — check my permissions."
        await interaction.edit_original_response(
            content=f"Application **{title[:100]}** saved.{note}",
            view=ApplicationsSetupView(self.guild),
        )


class MetadataModal(discord.ui.Modal, title="Application details"):
    def __init__(self, builder: ApplicationBuilderView):
        super().__init__()
        self.builder = builder
        self.title_input = discord.ui.TextInput(
            label="Title", max_length=100, default=builder.title or None
        )
        self.description_input = discord.ui.TextInput(
            label="Description",
            style=discord.TextStyle.paragraph,
            max_length=2000,
            default=builder.description or None,
        )
        self.add_item(self.title_input)
        self.add_item(self.description_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        title = self.title_input.value.strip()
        if not title:
            await interaction.response.send_message("The title can't be empty.", ephemeral=True)
            return
        self.builder.title = title
        self.builder.description = self.description_input.value.strip()
        await interaction.response.edit_message(content=self.builder.summary(), view=self.builder)


class QuestionModal(discord.ui.Modal, title="Add question"):
    def __init__(self, builder: ApplicationBuilderView):
        super().__init__()
        self.builder = builder
        self.question_input = discord.ui.TextInput(label="Question", max_length=500)
        self.options_input = discord.ui.TextInput(
            label="Choices (one per line, optional)",
            style=discord.TextStyle.paragraph,
            required=False,
            max_length=2000,
            placeholder="Leave empty for a text answer",
        )
        self.position_input = discord.ui.TextInput(
            label="Insert after # (empty = bottom, 0 = top)",
            required=False,
            max_length=3,
        )
        self.add_item(self.question_input)
        self.add_item(self.options_input)
        self.add_item(self.position_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        text = self.question_input.value.strip()
        if not text:
            await interaction.response.send_message(
                "The question can't be empty.", ephemeral=True
            )
            return
        options, error = parse_options(self.options_input.value)
        if error:
            await interaction.response.send_message(error, ephemeral=True)
            return
        position = self.position_input.value.strip()
        if position:
            try:
                number = int(position)
            except ValueError:
                number = -1
            if not 0 <= number <= len(self.builder.questions):
                await interaction.response.send_message(
                    f"The insert position must be between 0 and {len(self.builder.questions)}.",
                    ephemeral=True,
                )
                return
        else:
            number = len(self.builder.questions)
        self.builder.questions.insert(number, {"text": text, "options": options})
        self.builder.edit_button.disabled = False
        await interaction.response.edit_message(content=self.builder.summary(), view=self.builder)


class EditQuestionModal(discord.ui.Modal, title="Edit question"):
    def __init__(self, builder: ApplicationBuilderView):
        super().__init__()
        self.builder = builder
        self.number_input = discord.ui.TextInput(
            label=f"Question number (1-{len(builder.questions)})", max_length=3
        )
        self.question_input = discord.ui.TextInput(
            label="Question (blank = remove this one)",
            required=False,
            max_length=500,
        )
        self.options_input = discord.ui.TextInput(
            label="Choices (one per line, optional)",
            style=discord.TextStyle.paragraph,
            required=False,
            max_length=2000,
            placeholder="Leave empty for a text answer",
        )
        self.add_item(self.number_input)
        self.add_item(self.question_input)
        self.add_item(self.options_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            number = int(self.number_input.value.strip())
        except ValueError:
            number = 0
        if not 1 <= number <= len(self.builder.questions):
            await interaction.response.send_message(
                "That question number doesn't exist.", ephemeral=True
            )
            return
        text = self.question_input.value.strip()
        if not text:
            self.builder.questions.pop(number - 1)
            self.builder.edit_button.disabled = not self.builder.questions
            await interaction.response.edit_message(
                content=self.builder.summary(), view=self.builder
            )
            return
        options, error = parse_options(self.options_input.value)
        if error:
            await interaction.response.send_message(error, ephemeral=True)
            return
        self.builder.questions[number - 1] = {"text": text, "options": options}
        await interaction.response.edit_message(content=self.builder.summary(), view=self.builder)


class ManageApplicationsView(AdminOnlyView):
    def __init__(self, guild: discord.Guild):
        super().__init__(timeout=1800)
        self.guild = guild
        options = [
            discord.SelectOption(
                label=app["title"][:100] or "Untitled",
                value=app_id,
                description=f"{len(app['questions'])} questions"[:100],
            )
            for app_id, app in list(config["applications"].items())[:25]
        ]
        select = discord.ui.Select(placeholder="Pick an application", options=options)
        select.callback = self._picked
        self.add_item(select)
        back = discord.ui.Button(label="← Back", style=discord.ButtonStyle.grey, row=1)
        back.callback = self._back
        self.add_item(back)

    async def _picked(self, interaction: discord.Interaction) -> None:
        app_id = interaction.data["values"][0]
        app = config["applications"].get(app_id)
        if app is None:
            await interaction.response.send_message(
                "That application no longer exists.", ephemeral=True
            )
            return
        await interaction.response.edit_message(
            content=application_details(self.guild, app_id, app),
            view=ApplicationManageView(self.guild, app_id),
        )

    async def _back(self, interaction: discord.Interaction) -> None:
        await interaction.response.edit_message(
            content="**Applications setup** — channels, panels and active applications.",
            view=ApplicationsSetupView(self.guild),
        )


class ApplicationManageView(AdminOnlyView):
    def __init__(self, guild: discord.Guild, app_id: str):
        super().__init__(timeout=1800)
        self.guild = guild
        self.app_id = app_id
        for label, style, callback in (
            ("Edit", discord.ButtonStyle.blurple, self._edit),
            ("Remove", discord.ButtonStyle.danger, self._remove),
            ("← Back", discord.ButtonStyle.grey, self._back),
        ):
            button = discord.ui.Button(label=label, style=style)
            button.callback = callback
            self.add_item(button)

    async def _edit(self, interaction: discord.Interaction) -> None:
        app = config["applications"].get(self.app_id)
        if app is None:
            await interaction.response.send_message(
                "That application no longer exists.", ephemeral=True
            )
            return
        builder = ApplicationBuilderView(self.guild, existing=(self.app_id, app))
        await interaction.response.edit_message(content=builder.summary(), view=builder)

    async def _remove(self, interaction: discord.Interaction) -> None:
        app = config["applications"].get(self.app_id)
        if app is None:
            await interaction.response.send_message(
                "That application no longer exists.", ephemeral=True
            )
            return
        await interaction.response.edit_message(
            content=(
                f"Remove **{app['title']}**? Its panel is deleted and existing submissions "
                "stay in their threads. This can't be undone."
            ),
            view=RemoveApplicationView(self.guild, self.app_id),
        )

    async def _back(self, interaction: discord.Interaction) -> None:
        if not config["applications"]:
            await interaction.response.edit_message(
                content="No applications left.",
                view=ApplicationsSetupView(self.guild),
            )
            return
        await interaction.response.edit_message(
            content="**Manage applications** — pick one to edit or remove.",
            view=ManageApplicationsView(self.guild),
        )


class RemoveApplicationView(AdminOnlyView):
    def __init__(self, guild: discord.Guild, app_id: str):
        super().__init__(timeout=1800)
        self.guild = guild
        self.app_id = app_id
        for label, style, callback in (
            ("Remove application", discord.ButtonStyle.danger, self._remove),
            ("Cancel", discord.ButtonStyle.grey, self._cancel),
        ):
            button = discord.ui.Button(label=label, style=style)
            button.callback = callback
            self.add_item(button)

    async def _remove(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        app = config["applications"].pop(self.app_id, None)
        if app is None:
            await interaction.edit_original_response(
                content="That application no longer exists.",
                view=ApplicationsSetupView(self.guild),
            )
            return
        save()
        note = ""
        post = (
            self.guild.get_channel(config["applications_post_channel_id"])
            if config["applications_post_channel_id"]
            else None
        )
        if post is not None and app.get("panel_message_id"):
            try:
                message = await post.fetch_message(app["panel_message_id"])
                await message.delete()
            except discord.HTTPException:
                note = "\nI couldn't delete its panel message."
        await interaction.edit_original_response(
            content=f"Removed **{app['title']}**.{note}",
            view=ApplicationsSetupView(self.guild),
        )

    async def _cancel(self, interaction: discord.Interaction) -> None:
        app = config["applications"].get(self.app_id)
        if app is None:
            await interaction.response.edit_message(
                content="That application no longer exists.",
                view=ApplicationsSetupView(self.guild),
            )
            return
        await interaction.response.edit_message(
            content=application_details(self.guild, self.app_id, app),
            view=ApplicationManageView(self.guild, self.app_id),
        )


async def _post_panel(channel: discord.TextChannel, app_id: str, app: dict) -> discord.Message:
    message = await channel.send(
        embed=build_panel_embed(app),
        view=ApplicationApplyView(app_id),
        allowed_mentions=discord.AllowedMentions.none(),
    )
    app["panel_message_id"] = message.id
    return message
