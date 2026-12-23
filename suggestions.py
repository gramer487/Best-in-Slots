"""Weapon suggestions: weapon data, voting, leaderboard and its /setup page."""

from __future__ import annotations

import asyncio
import copy
import json
import lzma
import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import aiohttp
import discord

from config import config, save
from permissions import AdminOnlyView, is_admin

WEAPONS_PATH = Path(__file__).with_name("weapons.json")
PUBLIC_EXPORT_INDEX = "https://content.warframe.com/PublicExport/index_en.txt.lzma"
PUBLIC_EXPORT_MANIFEST = "https://content.warframe.com/PublicExport/Manifest/"
EXPORT_HEADERS = {"User-Agent": "BestInSlotsBot/1.0 (+https://discord.gg/bestinslots)"}
_EXPORT_CATEGORIES = {"LongGuns", "Pistols", "Melee", "SpaceGuns", "SentinelWeapons"}
_EXPORT_EXCLUDES = (
    "CreaturePetParts",
    "WoundedInfested",
    "MoaPetParts",
    "ZanukaPetParts",
    "Hoverboard",
    "OperatorAmplifiers",
    "InfKitGun",
    "ModularMelee",
    "SUModular",
)
_VARIANT_AFFIXES = {
    "prime",
    "prisma",
    "wraith",
    "vandal",
    "rakta",
    "vaykor",
    "sancti",
    "telos",
    "secura",
    "synoid",
    "dex",
    "mara",
    "mk1",
}
_TRIGGER_SUBCLASS = {
    "auto": "auto",
    "semi": "semi_auto",
    "charge": "charge",
    "held": "held",
    "burst": "burst",
    "active": "active",
    "duplex": "duplex",
    "auto burst": "auto_burst",
}
_MELEE_HINTS = (
    ("heavy_scythe", ("heavyscythe", "heavy scythe")),
    ("two_handed_nikana", ("twohandedkatana", "greatkatana", "2hkatana")),
    ("heavy_blade", ("greatsword", "heavyblade", "bigslash")),
    ("sword_and_shield", ("swordshield", "shieldandsword", "swordsandboards")),
    ("blade_and_whip", ("bladewhip", "bladeandwhip", "kusarigama")),
    ("dual_daggers", ("dualdagger", "dualsai")),
    ("dual_nikanas", ("dualkatana",)),
    ("gunblade", ("gunblade",)),
    ("warfan", ("warfan",)),
    ("assault_saw", ("ghoulsaw", "chainsaw")),
    ("sparring", ("sparring", "kickandpunch", "brassknuckles")),
    ("fist", ("fist", "gauntlet", "knuckle")),
    ("claws", ("claw",)),
    ("nunchaku", ("nunchaku", "nunchuck")),
    ("tonfa", ("tonfa",)),
    ("glaive", ("glaive", "boomerang")),
    ("hammer", ("hammer", "mace")),
    ("scythe", ("scythe",)),
    ("polearm", ("polearm", "halberd", "trident", "naginata")),
    ("staff", ("staff",)),
    ("machete", ("machete", "machette", "cutlass", "hatchet")),
    ("rapier", ("rapier",)),
    ("nikana", ("katana", "nikana")),
    ("dagger", ("dagger", "combatknife")),
    ("whip", ("whip",)),
    ("sword", ("sword",)),
)


def _load_weapons() -> dict[str, dict]:
    try:
        with open(WEAPONS_PATH, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError) as e:
        print(f"Couldn't load weapons.json: {e}")
        return {}


WEAPONS = _load_weapons()


async def weapon_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[discord.app_commands.Choice[str]]:
    """Matches on display name and internal id; startswith hits come first."""
    current = current.casefold()
    matches = [
        discord.app_commands.Choice(name=entry["display"], value=key)
        for key, entry in WEAPONS.items()
        if current in entry["display"].casefold() or current in key.casefold()
    ]
    matches.sort(key=lambda choice: not choice.name.casefold().startswith(current))
    return matches[:25]


def resolve_weapon(value: str) -> tuple[str, dict] | None:
    """Find a weapon by internal id or display name, case-insensitively."""
    if value in WEAPONS:
        return value, WEAPONS[value]
    folded = value.casefold()
    for key, entry in WEAPONS.items():
        if key.casefold() == folded or entry["display"].casefold() == folded:
            return key, entry
    return None


def _weapon_key(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", name.casefold().replace("&", " and ")).strip("_")


def _decode_index(raw: bytes) -> str:
    """Decode Warframe's public export index (raw LZMA1 with a 13-byte header)."""
    if len(raw) < 13:
        raise ValueError("Public export index is too short")
    props = raw[0]
    filters = [
        {
            "id": lzma.FILTER_LZMA1,
            "lc": props % 9,
            "lp": (props // 9) % 5,
            "pb": props // 45,
            "dict_size": int.from_bytes(raw[1:5], "little"),
        }
    ]
    data = lzma.LZMADecompressor(format=lzma.FORMAT_RAW, filters=filters).decompress(
        raw[13:]
    )
    return data.decode("utf-8")


async def _fetch_export(session: aiohttp.ClientSession) -> list[dict]:
    async with session.get(PUBLIC_EXPORT_INDEX, headers=EXPORT_HEADERS) as resp:
        resp.raise_for_status()
        index = _decode_index(await resp.read())
    manifest = next(
        (
            line.strip()
            for line in index.splitlines()
            if line.strip().startswith("ExportWeapons_en.json!")
        ),
        None,
    )
    if manifest is None:
        raise ValueError("ExportWeapons missing from public export index")
    async with session.get(
        PUBLIC_EXPORT_MANIFEST + manifest, headers=EXPORT_HEADERS
    ) as resp:
        resp.raise_for_status()
        data = await resp.json(content_type=None)
    return data.get("ExportWeapons") or []


def _is_tracked_weapon(entry: dict) -> bool:
    if entry.get("productCategory") not in _EXPORT_CATEGORIES:
        return False
    unique = entry.get("uniqueName", "")
    return not any(part in unique for part in _EXPORT_EXCLUDES)


def _guess_type(entry: dict) -> str:
    category = entry.get("productCategory")
    unique = entry.get("uniqueName", "").casefold()
    if category == "Pistols":
        return "secondary"
    if category == "Melee":
        return "melee"
    if category == "SpaceGuns":
        return "archgun"
    if category == "SentinelWeapons":
        return "robotic"
    if "crossbow" in unique or "xbow" in unique:
        return "crossbow"
    if "bow" in unique:
        return "bow"
    if "spear" in unique:
        return "speargun"
    if "shotgun" in unique:
        return "shotgun"
    if "launcher" in unique:
        return "launcher"
    if "sniper" in unique:
        return "sniper"
    return "rifle"


def _guess_subclass(entry: dict, weapon_type: str) -> str:
    unique = entry.get("uniqueName", "").casefold()
    name = entry.get("name", "").casefold()
    if weapon_type == "melee":
        for subclass, keywords in _MELEE_HINTS:
            if any(keyword in unique for keyword in keywords):
                return subclass
        if "dual" in unique or name.startswith(("dual ", "twin ")):
            return "dual_swords"
        return "melee"
    trigger = _TRIGGER_SUBCLASS.get((entry.get("trigger") or "auto").casefold(), "auto")
    if weapon_type == "secondary":
        parts = []
        if (
            name.startswith("ak")
            or "dual" in unique
            or "akimbo" in unique
            or name.startswith(("dual ", "twin "))
        ):
            parts.append("dual")
        if "throw" in unique:
            parts.append("thrown")
        description = (entry.get("description") or "").casefold()
        if "shotgun" in unique or "shotgun" in description:
            parts.append("shotgun")
        parts.append("semi" if trigger == "semi_auto" else trigger)
        return "_".join(parts)
    if weapon_type == "robotic":
        if "glaive" in unique or "boomerang" in unique:
            return "glaive"
        if "petmelee" in unique:
            return "melee"
        if "shotgun" in unique:
            kind = "shotgun"
        elif "sniper" in unique:
            kind = "sniper"
        elif "pistol" in unique:
            kind = "pistol"
        else:
            kind = "rifle"
        trig = "semi" if trigger == "semi_auto" else trigger
        return f"{kind}_{trig}"
    return trigger


def _variant_base(key: str, weapons: dict) -> str | None:
    parts = key.split("_")
    if len(parts) < 2:
        return None
    if parts[-1] in _VARIANT_AFFIXES:
        base = "_".join(parts[:-1])
        if base in weapons:
            return base
    if parts[0] in _VARIANT_AFFIXES:
        base = "_".join(parts[1:])
        if base in weapons:
            return base
    return None


def _merge_export(weapons: dict, entries: list[dict]) -> list[str]:
    """Merge exported weapons that aren't tracked yet into weapons, returning new keys."""
    known = set(weapons)
    for entry in weapons.values():
        known.update(entry.get("variants") or [])
    candidates = []
    seen = set()
    for entry in entries:
        if not _is_tracked_weapon(entry):
            continue
        key = _weapon_key(entry.get("name", ""))
        if not key or key in known or key in seen:
            continue
        seen.add(key)
        candidates.append((key, entry))
    added = []
    pending = []
    for key, entry in candidates:
        if _variant_base(key, weapons) is not None:
            pending.append((key, entry))
            continue
        weapons[key] = _new_entry(entry)
        added.append(key)
    for key, entry in pending:
        base = _variant_base(key, weapons)
        if base is not None:
            weapons[base].setdefault("variants", []).append(key)
        else:
            weapons[key] = _new_entry(entry)
        added.append(key)
    return added


def _new_entry(entry: dict) -> dict:
    weapon_type = _guess_type(entry)
    return {
        "display": entry["name"],
        "type": weapon_type,
        "subclass": _guess_subclass(entry, weapon_type),
        "flags": [],
    }


async def sync_weapons() -> list[str]:
    """Add weapons new in Warframe's public export to weapons.json."""
    try:
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=30)
        ) as session:
            entries = await _fetch_export(session)
    except (aiohttp.ClientError, ValueError, IndexError, lzma.LZMAError, TimeoutError) as e:
        print(f"Weapon export update failed: {e!r}")
        return []
    updated = copy.deepcopy(WEAPONS)
    added = _merge_export(updated, entries)
    if not added:
        return []
    try:
        with open(WEAPONS_PATH, "w", encoding="utf-8") as f:
            json.dump(updated, f, indent=2, ensure_ascii=False)
    except OSError as e:
        print(f"Couldn't save weapons.json: {e}")
        return []
    WEAPONS.clear()
    WEAPONS.update(updated)
    print(f"Added weapons from public export: {', '.join(added)}")
    return added


SUGGESTIONS_DB_PATH = Path(__file__).with_name("suggestions.db")
MIN_BOARD_UPDATE = 5.0
BOARD_SIZE = 10
PAGE_SIZE = 10

_board_task: asyncio.Task | None = None
_board_dirty = False
_last_board_update = 0.0


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(SUGGESTIONS_DB_PATH)
    conn.executescript(
        "CREATE TABLE IF NOT EXISTS votes ("
        "weapon_key TEXT NOT NULL, "
        "user_id INTEGER NOT NULL, "
        "voted_at REAL NOT NULL, "
        "PRIMARY KEY (weapon_key, user_id)"
        ");"
        "CREATE TABLE IF NOT EXISTS done_weapons ("
        "weapon_key TEXT PRIMARY KEY, "
        "done_at REAL NOT NULL"
        ");"
    )
    return conn


def cast_vote(weapon_key: str, user_id: int, voted_at: float | None = None) -> str:
    """Record one vote per user per weapon: 'ok', 'duplicate' or 'done'."""
    with closing(_connect()) as conn, conn:
        if conn.execute(
            "SELECT 1 FROM done_weapons WHERE weapon_key = ?", (weapon_key,)
        ).fetchone():
            return "done"
        cur = conn.execute(
            "INSERT OR IGNORE INTO votes (weapon_key, user_id, voted_at) VALUES (?, ?, ?)",
            (weapon_key, user_id, time.time() if voted_at is None else voted_at),
        )
        return "ok" if cur.rowcount else "duplicate"


def mark_done(weapon_key: str) -> bool:
    """Retire a weapon: delete its votes and block voting. False if already done."""
    with closing(_connect()) as conn, conn:
        cur = conn.execute(
            "INSERT OR IGNORE INTO done_weapons (weapon_key, done_at) VALUES (?, ?)",
            (weapon_key, time.time()),
        )
        conn.execute("DELETE FROM votes WHERE weapon_key = ?", (weapon_key,))
        return cur.rowcount > 0


def reset_suggestions() -> None:
    """Wipe every vote and the done weapons list."""
    with closing(_connect()) as conn, conn:
        conn.execute("DELETE FROM votes")
        conn.execute("DELETE FROM done_weapons")


def suggestion_count() -> int:
    """Distinct weapons with votes plus weapons marked done."""
    with closing(_connect()) as conn:
        voted = conn.execute("SELECT COUNT(DISTINCT weapon_key) FROM votes").fetchone()[0]
        done = conn.execute("SELECT COUNT(*) FROM done_weapons").fetchone()[0]
    return voted + done


def member_has_votes(user_id: int) -> bool:
    with closing(_connect()) as conn:
        return (
            conn.execute(
                "SELECT 1 FROM votes WHERE user_id = ? LIMIT 1", (user_id,)
            ).fetchone()
            is not None
        )


def can_mark_done(member: discord.abc.User) -> bool:
    if not isinstance(member, discord.Member):
        return False
    if is_admin(member):
        return True
    role_id = config["suggestion_done_role_id"]
    return bool(role_id) and any(role.id == role_id for role in member.roles)


def vote_weight(member: discord.Member | None) -> int:
    """Highest configured role weight the member has; everyone else counts as 1."""
    if member is None:
        return 1
    role_ids = {role.id for role in member.roles}
    best = 1
    for role_id, weight in (config.get("suggestion_role_weights") or {}).items():
        try:
            if int(role_id) in role_ids:
                best = max(best, int(weight))
        except (TypeError, ValueError):
            continue
    return best


def _ranked_weapons(guild: discord.Guild | None) -> list[str]:
    """Active weapon keys by total weight, ties broken by most recent vote."""
    with closing(_connect()) as conn:
        rows = conn.execute(
            "SELECT v.weapon_key, v.user_id, v.voted_at FROM votes v "
            "LEFT JOIN done_weapons d ON d.weapon_key = v.weapon_key "
            "WHERE d.weapon_key IS NULL"
        ).fetchall()
    totals: dict[str, int] = {}
    latest: dict[str, float] = {}
    for key, user_id, voted_at in rows:
        member = guild.get_member(user_id) if guild is not None else None
        totals[key] = totals.get(key, 0) + vote_weight(member)
        if voted_at > latest.get(key, float("-inf")):
            latest[key] = voted_at
    return sorted(
        totals,
        key=lambda key: (
            -totals[key],
            -latest[key],
            WEAPONS.get(key, {}).get("display", key).casefold(),
        ),
    )


def build_board_embed(
    guild: discord.Guild | None, ranked: list[str] | None = None
) -> discord.Embed:
    """Leaderboard embed: top 10 weapon titles plus a count of the rest."""
    if ranked is None:
        ranked = _ranked_weapons(guild)
    embed = discord.Embed(
        title="Weapon Suggestion Leaderboard", color=discord.Color.blurple()
    )
    if not ranked:
        embed.description = "No weapon suggestions yet — use `/suggestion` to vote."
        return embed
    lines = []
    for index, key in enumerate(ranked[:BOARD_SIZE], start=1):
        display = WEAPONS.get(key, {}).get("display", key)
        lines.append(f"{index}. {display}")
    more = len(ranked) - BOARD_SIZE
    if more > 0:
        lines.append(f"…and {more} more weapon{'s' if more != 1 else ''}")
    embed.description = "\n".join(lines)
    return embed


def _rest_page_embed(weapons: list[str], page: int) -> discord.Embed:
    """One page of the weapons ranked below the top 10, numbered from 11."""
    total_pages = (len(weapons) + PAGE_SIZE - 1) // PAGE_SIZE
    start = page * PAGE_SIZE
    lines = [
        f"{BOARD_SIZE + start + offset}. {WEAPONS.get(key, {}).get('display', key)}"
        for offset, key in enumerate(weapons[start:start + PAGE_SIZE], start=1)
    ]
    embed = discord.Embed(
        title="More suggested weapons",
        description="\n".join(lines),
        color=discord.Color.blurple(),
    )
    embed.set_footer(text=f"Page {page + 1}/{total_pages}")
    return embed


class SuggestionRestPagesView(discord.ui.View):
    """Ephemeral Previous/Next pager for weapons ranked below the top 10."""

    def __init__(self, weapons: list[str], page: int = 0):
        super().__init__(timeout=180)
        self.weapons = weapons
        self.page = page
        self.total_pages = (len(weapons) + PAGE_SIZE - 1) // PAGE_SIZE
        if self.total_pages <= 1:
            return
        self.prev_button = discord.ui.Button(
            label="← Previous", style=discord.ButtonStyle.grey
        )
        self.prev_button.callback = self._previous
        self.add_item(self.prev_button)
        self.next_button = discord.ui.Button(
            label="Next →", style=discord.ButtonStyle.grey
        )
        self.next_button.callback = self._next
        self.add_item(self.next_button)
        self._update_buttons()

    def _update_buttons(self) -> None:
        self.prev_button.disabled = self.page <= 0
        self.next_button.disabled = self.page >= self.total_pages - 1

    async def _previous(self, interaction: discord.Interaction) -> None:
        self.page -= 1
        self._update_buttons()
        await interaction.response.edit_message(
            embed=_rest_page_embed(self.weapons, self.page), view=self
        )

    async def _next(self, interaction: discord.Interaction) -> None:
        self.page += 1
        self._update_buttons()
        await interaction.response.edit_message(
            embed=_rest_page_embed(self.weapons, self.page), view=self
        )


class SuggestionBoardView(discord.ui.View):
    """Persistent button under the leaderboard that opens the rest of the weapons."""

    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Show remaining weapons",
        style=discord.ButtonStyle.secondary,
        custom_id="suggestions_show_rest",
    )
    async def show_rest(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        weapons = _ranked_weapons(interaction.guild)[BOARD_SIZE:]
        if not weapons:
            await interaction.response.send_message(
                "There are no more weapons to show.", ephemeral=True
            )
            return
        await interaction.response.send_message(
            embed=_rest_page_embed(weapons, 0),
            view=SuggestionRestPagesView(weapons, 0),
            ephemeral=True,
        )


def register(bot: discord.Client) -> None:
    """Re-attach the leaderboard button after every restart."""
    bot.add_view(SuggestionBoardView())


async def _refresh_board(bot: discord.Client) -> None:
    channel_id = config["suggestion_channel_id"]
    channel = bot.get_channel(channel_id) if channel_id else None
    if channel is None:
        return
    guild = getattr(channel, "guild", None)
    ranked = _ranked_weapons(guild)
    embed = build_board_embed(guild, ranked)
    view = SuggestionBoardView() if len(ranked) > BOARD_SIZE else None
    message_id = config["suggestion_board_message_id"]
    if message_id:
        try:
            await channel.get_partial_message(message_id).edit(embed=embed, view=view)
            return
        except discord.NotFound:
            config["suggestion_board_message_id"] = None
            save()
        except discord.HTTPException as e:
            print(f"Suggestion leaderboard edit failed: {e}")
            return
    try:
        message = await channel.send(embed=embed, view=view)
    except discord.HTTPException as e:
        print(f"Suggestion leaderboard post failed: {e}")
        return
    config["suggestion_board_message_id"] = message.id
    save()


async def _board_worker(bot: discord.Client) -> None:
    """Coalesce board changes and edit the message at most once per 5 seconds."""
    global _board_dirty, _last_board_update
    while _board_dirty:
        delay = _last_board_update + MIN_BOARD_UPDATE - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)
        _board_dirty = False
        _last_board_update = time.monotonic()
        try:
            await _refresh_board(bot)
        except Exception as e:
            print(f"Suggestion leaderboard update failed: {e}")


def schedule_board_refresh(bot: discord.Client) -> None:
    """Queue a leaderboard refresh; newer changes coalesce into the next edit."""
    global _board_task, _board_dirty
    _board_dirty = True
    if _board_task is None or _board_task.done():
        _board_task = asyncio.create_task(_board_worker(bot))


class ResetSuggestionsView(discord.ui.View):
    """Ephemeral confirmation before wiping all votes and done weapons."""

    def __init__(self):
        super().__init__(timeout=60)

    @discord.ui.button(label="Reset", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        reset_suggestions()
        schedule_board_refresh(interaction.client)
        await interaction.response.edit_message(
            content="✅ Reset — all votes and done weapons were cleared.", view=None
        )

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.edit_message(content="Reset cancelled.", view=None)


_SUGGESTIONS_SETUP_TEXT = (
    "**Suggestion setup** — pick the leaderboard channel, the role that can use "
    "`/done`, and configure vote weights."
)


def _weights_content(guild: discord.Guild) -> str:
    weights = config["suggestion_role_weights"]
    rows = []
    for role_id, weight in sorted(weights.items(), key=lambda item: -int(item[1])):
        try:
            role = guild.get_role(int(role_id))
        except (TypeError, ValueError):
            role = None
        label = role.mention if role is not None else f"deleted role {role_id}"
        rows.append(f"• {label} — **{weight}** vote{'s' if int(weight) != 1 else ''}")
    listing = "\n".join(rows) if rows else "No custom weights — every vote counts as 1."
    return (
        "**Vote weights** — pick a role to set how many votes it counts as. "
        "If a member has several weighted roles, the highest one applies; "
        "set a weight to 0 to remove it.\n\n"
        f"{listing}"
    )


class RoleWeightModal(discord.ui.Modal, title="Vote weight"):
    weight = discord.ui.TextInput(
        label="Votes this role counts as (0 removes)",
        placeholder="e.g. 3",
        max_length=5,
    )

    def __init__(self, role: discord.Role):
        super().__init__()
        self.role = role
        existing = (config["suggestion_role_weights"] or {}).get(str(role.id))
        if existing is not None:
            self.weight.default = str(existing)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not is_admin(interaction.user):
            await interaction.response.send_message(
                "Only administrators can use setup.", ephemeral=True
            )
            return
        try:
            weight = int(str(self.weight.value).strip())
        except ValueError:
            weight = -1
        if weight < 0:
            await interaction.response.send_message(
                "Enter a whole number of 0 or more (0 removes the role).",
                ephemeral=True,
            )
            return
        key = str(self.role.id)
        if weight == 0:
            config["suggestion_role_weights"].pop(key, None)
        else:
            config["suggestion_role_weights"][key] = weight
        save()
        schedule_board_refresh(interaction.client)
        await interaction.response.edit_message(
            content=_weights_content(interaction.guild),
            view=SuggestionWeightsView(interaction.guild),
        )


class SuggestionWeightsView(AdminOnlyView):
    """Setup page: per-role vote weights."""

    def __init__(self, guild: discord.Guild):
        super().__init__(timeout=300)
        self.guild = guild
        self.role_select = discord.ui.RoleSelect(
            placeholder="Pick a role to set its vote weight",
            min_values=1,
            max_values=1,
            row=0,
        )
        self.role_select.callback = self._pick_role
        self.add_item(self.role_select)

    async def _pick_role(self, interaction: discord.Interaction) -> None:
        values = self.role_select.values
        if not values:
            await interaction.response.defer()
            return
        role = self.guild.get_role(values[0].id)
        if role is None:
            await interaction.response.send_message(
                "That role no longer exists — pick it again.", ephemeral=True
            )
            return
        await interaction.response.send_modal(RoleWeightModal(role))

    @discord.ui.button(label="← Back", style=discord.ButtonStyle.grey, row=1)
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.edit_message(
            content=_SUGGESTIONS_SETUP_TEXT,
            view=SuggestionSetupView(interaction.guild),
        )


class SuggestionSetupView(AdminOnlyView):
    """Setup page: leaderboard channel, /done role and vote weights."""

    def __init__(self, guild: discord.Guild):
        super().__init__(timeout=300)
        self.guild = guild
        channel_default = (
            [guild.get_channel(config["suggestion_channel_id"])]
            if config["suggestion_channel_id"]
            and guild.get_channel(config["suggestion_channel_id"])
            else []
        )
        self.channel_select = discord.ui.ChannelSelect(
            placeholder="Channel for the suggestion leaderboard",
            channel_types=[discord.ChannelType.text],
            min_values=1,
            max_values=1,
            row=0,
            default_values=channel_default,
        )
        done_default = (
            [guild.get_role(config["suggestion_done_role_id"])]
            if config["suggestion_done_role_id"]
            and guild.get_role(config["suggestion_done_role_id"])
            else []
        )
        self.done_select = discord.ui.RoleSelect(
            placeholder="Role that can use /done",
            min_values=1,
            max_values=1,
            row=1,
            default_values=done_default,
        )
        for select in (self.channel_select, self.done_select):
            select.callback = self._ack
            self.add_item(select)

    async def _ack(self, interaction: discord.Interaction) -> None:
        # Selects are only read when "Save" is pressed — just acknowledge the pick.
        await interaction.response.defer()

    @discord.ui.button(label="← Back", style=discord.ButtonStyle.grey, row=2)
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        from views import SetupMenuView

        await interaction.response.edit_message(
            content="**Setup** — what do you want to configure?",
            view=SetupMenuView(interaction.guild),
        )

    @discord.ui.button(label="Save suggestion setup", style=discord.ButtonStyle.green, row=2)
    async def save(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        # Untouched selects return empty values — fall back to the shown defaults.
        channels = self.channel_select.values or self.channel_select.default_values
        roles = self.done_select.values or self.done_select.default_values
        if not channels or not roles:
            await interaction.response.send_message(
                "Pick a channel and a role for /done first.", ephemeral=True
            )
            return
        channel = self.guild.get_channel(channels[0].id)
        role = self.guild.get_role(roles[0].id)
        if channel is None or role is None:
            await interaction.response.send_message(
                "Something picked here no longer exists — pick it again.", ephemeral=True
            )
            return
        old_channel_id = config["suggestion_channel_id"]
        old_message_id = config["suggestion_board_message_id"]
        changed = old_channel_id != channel.id
        config["suggestion_channel_id"] = channel.id
        config["suggestion_done_role_id"] = role.id
        if changed:
            config["suggestion_board_message_id"] = None
        save()
        await interaction.response.edit_message(
            content=(
                f"✅ Suggestions saved! Leaderboard posts in {channel.mention} "
                f"and {role.mention} can use `/done`."
            ),
            view=None,
        )
        if changed and old_channel_id and old_message_id:
            old_channel = self.guild.get_channel(old_channel_id)
            if old_channel is not None:
                try:
                    await old_channel.get_partial_message(old_message_id).delete()
                except discord.HTTPException:
                    pass
        schedule_board_refresh(interaction.client)

    @discord.ui.button(label="Vote weights", style=discord.ButtonStyle.blurple, row=2)
    async def weights(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.edit_message(
            content=_weights_content(self.guild),
            view=SuggestionWeightsView(self.guild),
        )

    @discord.ui.button(label="Reset suggested weapons", style=discord.ButtonStyle.danger, row=2)
    async def reset(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not suggestion_count():
            await interaction.response.send_message(
                "No weapons have been suggested yet — there's nothing to reset.",
                ephemeral=True,
            )
            return
        await interaction.response.send_message(
            "Reset everything? This deletes every vote and the done weapons list.",
            view=ResetSuggestionsView(),
            ephemeral=True,
        )
