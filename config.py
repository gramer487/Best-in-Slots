"""JSON config store for the LFG bot. Shared module-level `config` dict."""

import copy
import json
from pathlib import Path

CONFIG_PATH = Path(__file__).with_name("config.json")

_DEFAULTS = {
    "presence": {"type": "watching", "text": "do /suggestion for BiS req"},
    "guild_id": None,
    "channel_id": None,
    "panel_message_id": None,
    "lfg_message_id": None,
    "status_message_id": None,  # world state embed (arbitration + SP cascade flag)
    "button_roles": [None, None, None],  # roles behind the 3 self-role buttons
    "ping_roles": [],  # roles LFG posts are allowed to ping
    "admin_role_id": None,  # role allowed to run /setup (in addition to server admins)
    "command_log_channel_id": None,  # channel that logs every command use
    "threads": {},  # str(thread_id) -> {"created": iso, "host": user_id, "delete_at": iso?}
    "suggestion_channel_id": None,  # channel that receives /suggestion embeds
    "suggestion_ping_role_id": None,  # role pinged for each suggestion
    "suggestions": [],  # internal weapon ids already suggested (one per weapon)
    "modmail_embed_channel_id": None,  # where the "contact a moderator" panel is posted
    "modmail_ping_roles": [],  # roles pinged when a new modmail opens
    "modmail_mod_role_id": None,  # role that sees the modmail category and can reply
    "modmail_log_channel_id": None,  # forum channel that receives closed-mail transcripts
    "modmail_category_id": None,  # staff-only category holding the modmail channels
    "modmail_panel_message_id": None,
    "modmails": {},  # str(user_id) -> modmail channel id
    "modmail_closes": {},  # str(channel_id) -> {"user_id", "close_at": iso, "warned": bool}
    "modmail_alerts": {},  # str(modmail_channel_id) -> [moderator ids pinged on user replies]
    "modmail_history": {},  # str(user_id) -> [{"thread": forum thread id, "title": ...}]
    "modmail_last_reply": {},  # str(channel_id) -> ids of the last reply and its moderator
    "applications_post_channel_id": None,  # public channel holding the Apply panels
    "applications_review_channel_id": None,  # legacy fallback for apps without their own channel
    "applications_reviewer_role_id": None,  # role that can approve/deny submissions
    "applications": {},  # str(app_id) -> app definition + panel_message_id
    "application_submissions": {},  # str(thread_id) -> submission record + status
    "tags": {},  # str(name) -> {"content", "author_id", "created": iso, "uses"}
    "vc_hub_channel_id": None,  # voice channel that creates a personal channel on join
    "vc_log_channel_id": None,  # channel that receives voice create/button activity
    "vc_restrict_role_id": None,  # role that Lock and Hide deny access to
    "voice_channels": {},  # str(channel_id) -> {"owner_id", "panel_message_id", "locked", "hidden"}
    "giveaway_channel_id": None,  # default channel giveaways are posted in
    "giveaway_ping_role_id": None,  # role pinged for each new giveaway
    "giveaway_manager_role_id": None,  # role that can create and manage giveaways
    "giveaway_blacklist_role_id": None,  # role whose members cannot enter giveaways
    "giveaway_log_channel_id": None,  # channel that logs every created giveaway
    "giveaways": {},  # str(giveaway_id) -> giveaway record, entries and winners
    "giveaway_role_tiers": [  # three roles auto-assigned by giveaway host points
        {"role_id": None, "points": None},
        {"role_id": None, "points": None},
        {"role_id": None, "points": None},
    ],
}

config = copy.deepcopy(_DEFAULTS)
if CONFIG_PATH.exists():
    with open(CONFIG_PATH, encoding="utf-8") as f:
        config.update(json.load(f))


def save() -> None:
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(config, f, indent=2, ensure_ascii=False)
