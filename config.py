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
    # str(panel_id) -> {"title", "description", "role_ids", "channel_id", "message_id"}
    "button_panels": {},
    "ping_roles": [],  # roles LFG posts are allowed to ping
    "admin_role_id": None,  # role allowed to run /setup (in addition to server admins)
    "command_log_channel_id": None,  # channel that logs every command use
    "threads": {},  # str(thread_id) -> {"created": iso, "host": user_id, "delete_at": iso?}
    "suggestion_channel_id": None,  # channel that shows the suggestion leaderboard
    "suggestion_board_message_id": None,  # leaderboard embed message, edited in place
    "suggestion_done_role_id": None,  # role allowed to use /done (admins can too)
    "suggestion_role_weights": {},  # str(role_id) -> vote weight (highest role applies)
    "mail_panel_channel_id": None,  # channel that shows one contact panel per mail
    "mail_log_channel_id": None,  # forum channel that receives live mail logs
    # str(mail_id) -> {"name", "description", "ping_role_ids", "access_role_ids",
    #                  "category_id", "panel_message_id"}
    "mails": {},
    # str(channel_id) -> {"user_id": int, "mail_id": str,
    #                     "log_thread_id": int, "log_title": str}
    "mail_channels": {},
    "mail_closes": {},  # str(channel_id) -> {"user_id", "close_at": iso, "warned": bool}
    "mail_alerts": {},  # str(mail_channel_id) -> [moderator ids pinged on user replies]
    "mail_history": {},  # str(user_id) -> [{"thread": forum thread id, "title": ...}]
    "mail_last_reply": {},  # str(channel_id) -> ids of the last reply and its moderator
    "applications_post_channel_id": None,  # public channel holding the Apply panels
    "applications_review_channel_id": None,  # legacy fallback for apps without their own channel
    "applications_reviewer_role_id": None,  # role that can approve/deny submissions
    "applications_log_channel_id": None,  # channel that logs approved applications
    "applications": {},  # str(app_id) -> app definition + panel_message_id
    "application_submissions": {},  # str(thread_id) -> submission record + status
    "tags": {},  # str(name) -> {"content", "author_id", "created": iso, "uses",
                 #                "periodic"?: {"interval": seconds, "channel_id"?,
                 #                              "next_post"?, "last_message_id"?}}
    "vc_hub_channel_id": None,  # voice channel that creates a personal channel on join
    "vc_log_channel_id": None,  # text channel/forum thread for voice create/button activity
    "vc_mod_role_id": None,  # role that is immune to blacklists and can always join
    "voice_channels": {},  # str(channel_id) -> {"owner_id", "panel_message_id", "log_message_id"}
    "giveaway_channel_id": None,  # default channel giveaways are posted in
    "giveaway_ping_role_id": None,  # role pinged for each new giveaway
    "giveaway_manager_role_id": None,  # role that can create and manage giveaways
    "giveaway_blacklist_role_id": None,  # role whose members cannot enter giveaways
    "giveaway_log_channel_id": None,  # channel that logs every created giveaway
    "giveaway_activity_channel_ids": [],  # channels where messages award entry activity
    "giveaway_activity_gate_enabled": False,  # require activity points to enter giveaways
    # str(user_id) -> {"points": int, "last_awarded": epoch seconds}
    "giveaway_activity": {},
    "patchnote_channel_id": None,  # channel that receives Warframe patch notes
    "patchnote_ping_role_id": None,  # optional role pinged for each new patch note
    "patchnotes_seen": [],  # patch-note page links already posted
    "warframe_source_category_id": None,  # category holding the first half of the forums
    # categories created by the bot for the rest of the forums (replica/overflow)
    "warframe_replica_category_ids": [],
    # str(forum_id) -> {"name": warframe name, "navigation_thread_id": int | None}
    "warframe_forums": {},
    "warframe_initial_setup_done": False,  # new Warframes go to the replica categories
    "warframe_navigation_channel_id": None,  # channel with the list of all Warframe forums
    "warframe_navigation_message_id": None,
    "warframe_sync_status": {
        "running": False,
        "total": 0,
        "done": 0,
        "current": "",
        "error": None,
    },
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
