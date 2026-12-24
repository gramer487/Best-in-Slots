"""Warframe build forums: one forum per Warframe with a live pinned navigation post."""

from __future__ import annotations

import asyncio
import datetime as dt
import lzma

import aiohttp
import discord

from config import config, save
from permissions import AdminOnlyView

PUBLIC_EXPORT_INDEX = "https://content.warframe.com/PublicExport/index_en.txt.lzma"
PUBLIC_EXPORT_MANIFEST = "https://content.warframe.com/PublicExport/Manifest/"
EXPORT_HEADERS = {"User-Agent": "BestInSlotsBot/1.0 (+https://discord.gg/bestinslots)"}
TAG_NAMES = ("Warframe", "Weapon", "Companion")
CATEGORY_CHANNEL_LIMIT = 50
MIN_SOURCE_SLOTS = 34  # the 67 base Warframes split 34/33
NAV_SUFFIX = " Navigation + Introduction"
NAVIGATION_LIST_TITLE = "Warframe builds"
TEST_FORUM_NAME = "Test"
REFRESH_DEBOUNCE = 2.0
SYNC_RETRY_DELAYS = (5, 15, 30, 60)
_base_warframe_names: list[str] = []


def decode_index(raw: bytes) -> str:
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


def filter_base_warframes(entries: list[dict]) -> list[str]:
    """Base Warframes only (no Prime/Umbra variants), sorted alphabetically."""
    names = set()
    for entry in entries:
        name = entry.get("name")
        if entry.get("productCategory") != "Suits" or not isinstance(name, str):
            continue
        words = name.split()
        if "Prime" in words or "Umbra" in words:
            continue
        names.add(name)
    return sorted(names)


async def fetch_base_warframes() -> list[str]:
    """The current base Warframe list straight from Warframe's public export."""
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
        async with session.get(PUBLIC_EXPORT_INDEX, headers=EXPORT_HEADERS) as resp:
            resp.raise_for_status()
            index = decode_index(await resp.read())
        manifest = next(
            (
                line.strip()
                for line in index.splitlines()
                if line.strip().startswith("ExportWarframes_en.json!")
            ),
            None,
        )
        if manifest is None:
            raise ValueError("ExportWarframes missing from public export index")
        async with session.get(
            PUBLIC_EXPORT_MANIFEST + manifest, headers=EXPORT_HEADERS
        ) as resp:
            resp.raise_for_status()
            data = await resp.json(content_type=None)
    return filter_base_warframes(data.get("ExportWarframes") or [])


def nav_thread_name(warframe_name: str) -> str:
    return f"{warframe_name}{NAV_SUFFIX}"[:100]


def _escape_link_text(text: str) -> str:
    return str(text).replace("[", r"\[").replace("]", r"\]")


def _thread_tags(thread) -> set[str]:
    tags = getattr(thread, "applied_tags", None) or []
    names = set()
    for tag in tags:
        name = getattr(tag, "name", None)
        if name is None:
            name = str(tag)
        names.add(name.casefold())
    return names


def _as_utc(value: dt.datetime | None) -> dt.datetime:
    if value is None:
        return dt.datetime.min.replace(tzinfo=dt.timezone.utc)
    if value.tzinfo is None:
        return value.replace(tzinfo=dt.timezone.utc)
    return value


def _thread_sort_key(thread, sort_order) -> tuple[dt.datetime, int]:
    created = _as_utc(getattr(thread, "created_at", None))
    if sort_order == discord.ForumOrderType.creation_date:
        stamp = created
    else:
        last_id = getattr(thread, "last_message_id", None)
        try:
            stamp = discord.utils.snowflake_time(last_id) if last_id else created
        except (TypeError, ValueError):
            stamp = created
    return (_as_utc(stamp), getattr(thread, "id", 0))


def _fit_description(
    build_lines: list[str], builders_line: str, reviewed_line: str = ""
) -> str:
    header = "# __Builds__ "
    footer = builders_line
    if reviewed_line:
        footer += "\n" + reviewed_line
    if len(footer) > 4095:
        footer = footer[:4094] + "…"
    if not build_lines:
        return f"{header}\n\n{footer}"
    build_text = "\n".join(build_lines)
    max_build = 4096 - len(header) - 1 - 2 - len(footer)
    if max_build <= 0:
        return f"{header}\n\n{footer}"
    if len(build_text) > max_build:
        truncated = build_text[:max_build]
        cut = truncated.rfind("\n")
        if cut > 0:
            truncated = truncated[:cut]
        build_text = truncated
    if not build_text:
        return f"{header}\n\n{footer}"
    return f"{header}\n{build_text}\n\n{footer}"


def _format_build_line(thread, flavour: str | None, indent: str = "") -> str:
    line = f"{indent}- [{_escape_link_text(thread.name)}]({thread.jump_url})"
    if flavour:
        line += f" {flavour}"
    return line


def build_navigation_embed(
    warframe_name: str,
    threads,
    *,
    sort_order=None,
    starter_texts: dict[int, str | None] | None = None,
    reviewer_ids: dict[int, tuple[int, ...]] | None = None,
) -> discord.Embed:
    """Build the navigation embed from a forum's threads."""
    starter_texts = starter_texts or {}
    reviewer_ids = reviewer_ids or {}
    nav_name = nav_thread_name(warframe_name)
    included = [
        thread for thread in threads if getattr(thread, "name", None) != nav_name
    ]
    included.sort(
        key=lambda thread: _thread_sort_key(thread, sort_order), reverse=True
    )

    parents = []
    children = []
    build_threads = []
    for thread in included:
        tags = _thread_tags(thread)
        if "warframe" in tags:
            parents.append(thread)
            build_threads.append(thread)
        elif tags & {"weapon", "companion"}:
            children.append(thread)
            build_threads.append(thread)

    # A Weapon/Companion thread belongs to the Warframe thread whose name is its
    # prefix ("Atlas sun and moon" -> "Atlas sun and moon weapon thread").
    # Check longer parent names first so a shorter prefix can't steal a child.
    children_by_parent: dict[int, list] = {}
    unmatched_children = list(children)
    for parent in sorted(parents, key=lambda p: len(p.name or ""), reverse=True):
        prefix = (parent.name or "").casefold()
        matched = []
        if prefix:
            remaining = []
            for child in unmatched_children:
                if (child.name or "").casefold().startswith(prefix):
                    matched.append(child)
                else:
                    remaining.append(child)
            unmatched_children = remaining
        children_by_parent[id(parent)] = matched

    build_lines = []
    for parent in parents:
        flavour = starter_texts.get(getattr(parent, "id", None))
        build_lines.append(_format_build_line(parent, flavour))
        for child in children_by_parent.get(id(parent), []):
            build_lines.append(_format_build_line(child, None, "  "))
    # Orphans are not expected, but keeping them visible is safer than dropping them.
    for child in unmatched_children:
        build_lines.append(_format_build_line(child, None))

    counts: dict[int, int] = {}
    for thread in build_threads:
        owner_id = getattr(thread, "owner_id", None)
        if owner_id is not None:
            counts[owner_id] = counts.get(owner_id, 0) + 1
    ordered_authors = sorted(counts, key=lambda uid: (-counts[uid], uid))
    builders_line = "## __Builders__:"
    if ordered_authors:
        builders_line += " " + ", ".join(f"<@{uid}>" for uid in ordered_authors)

    review_counts: dict[int, int] = {}
    for parent in parents:
        for user_id in reviewer_ids.get(getattr(parent, "id", None), ()):
            review_counts[user_id] = review_counts.get(user_id, 0) + 1
    ordered_reviewers = sorted(
        review_counts, key=lambda uid: (-review_counts[uid], uid)
    )
    reviewed_line = "## __Reviewed by__:"
    if ordered_reviewers:
        reviewed_line += " " + ", ".join(f"<@{uid}>" for uid in ordered_reviewers)

    embed = discord.Embed(
        title="Build Navigation",
        description=_fit_description(build_lines, builders_line, reviewed_line),
    )
    embed.set_author(name=warframe_name)
    return embed


_UNSET = object()
_forum_threads: dict[int, dict[int, discord.Thread]] = {}
_forum_stats: dict[int, tuple[int, int]] = {}
_thread_parents: dict[int, int] = {}
_thread_tags_cache: dict[int, set[str]] = {}
_starter_cache: dict[int, str | None] = {}
_reviewer_cache: dict[int, tuple[int | None, tuple[int, ...]]] = {}


def _is_nav_thread(thread, record: dict) -> bool:
    if getattr(thread, "id", None) == record.get("navigation_thread_id"):
        return True
    name = record.get("name") or ""
    return bool(name) and getattr(thread, "name", None) == nav_thread_name(name)


def _flavour_text(content: str | None) -> str | None:
    text = (content or "").strip()
    if not text or len(text.splitlines()) > 2:
        return None
    return text


def _extract_reviewers(message, owner_id) -> tuple[int, ...]:
    ids = []
    seen = set()
    for user in getattr(message, "mentions", None) or ():
        user_id = getattr(user, "id", None)
        if user_id is None or user_id == owner_id or getattr(user, "bot", False):
            continue
        if user_id not in seen:
            seen.add(user_id)
            ids.append(user_id)
    return tuple(ids)


def _remember_thread(thread, *, parent_id=None) -> None:
    thread_id = getattr(thread, "id", None)
    if thread_id is None:
        return
    if parent_id is None:
        parent_id = getattr(thread, "parent_id", None)
    if parent_id is not None:
        _thread_parents[thread_id] = parent_id
        cached = _forum_threads.get(parent_id)
        if cached is not None:
            cached[thread_id] = thread
    if hasattr(thread, "applied_tags"):
        _thread_tags_cache[thread_id] = _thread_tags(thread)


def _forget_thread(thread_id, *, drop_messages: bool = True) -> None:
    if thread_id is None:
        return
    for cached in _forum_threads.values():
        cached.pop(thread_id, None)
    _thread_parents.pop(thread_id, None)
    _thread_tags_cache.pop(thread_id, None)
    if drop_messages:
        _starter_cache.pop(thread_id, None)
        _reviewer_cache.pop(thread_id, None)


def _compute_forum_stats(threads, record: dict) -> tuple[int, int]:
    non_nav = [thread for thread in threads if not _is_nav_thread(thread, record)]
    builds = sum(1 for thread in non_nav if "warframe" in _thread_tags(thread))
    return (len(non_nav), builds)


def _update_forum_stats(
    forum_id: int, total_delta: int = 0, build_delta: int = 0
) -> bool:
    if forum_id not in _forum_stats:
        return False
    total, builds = _forum_stats[forum_id]
    updated = (max(0, total + total_delta), max(0, builds + build_delta))
    if updated == (total, builds):
        return False
    _forum_stats[forum_id] = updated
    return True


async def _load_forum_threads(
    guild: discord.Guild,
    forum: discord.ForumChannel,
    *,
    preloaded_active=None,
    force: bool = False,
) -> dict[int, discord.Thread]:
    if not force:
        cached = _forum_threads.get(forum.id)
        if cached is not None:
            for thread in cached.values():
                _remember_thread(thread, parent_id=forum.id)
            return cached
    if preloaded_active is not None:
        active = list(preloaded_active)
    else:
        try:
            all_active = await guild.active_threads()
            active = [
                thread
                for thread in all_active
                if getattr(thread, "parent_id", None) == forum.id
            ]
        except (AttributeError, discord.HTTPException) as e:
            print(f"Couldn't fetch active threads for forum {forum.id}: {e}")
            active = list(getattr(forum, "threads", None) or [])
    threads: dict[int, discord.Thread] = {}
    try:
        async for thread in forum.archived_threads(limit=None):
            threads[thread.id] = thread
    except discord.Forbidden as e:
        print(f"Can't read archived threads for forum {forum.id}: {e}")
    except discord.HTTPException as e:
        print(f"Couldn't fetch archived threads for forum {forum.id}: {e}")
    for thread in active:
        threads[thread.id] = thread
    _forum_threads[forum.id] = threads
    for thread in threads.values():
        _remember_thread(thread, parent_id=forum.id)
    return threads


async def _get_starter_text(thread) -> str | None:
    thread_id = getattr(thread, "id", None)
    if thread_id is None:
        return None
    if thread_id in _starter_cache:
        return _starter_cache[thread_id]
    try:
        message = await thread.fetch_message(thread_id)
    except discord.NotFound:
        _starter_cache[thread_id] = None
        return None
    except discord.HTTPException as e:
        print(f"Couldn't fetch starter message for thread {thread_id}: {e}")
        return None
    text = _flavour_text(getattr(message, "content", None))
    _starter_cache[thread_id] = text
    return text


async def _get_reviewers(thread) -> tuple[int, ...]:
    thread_id = getattr(thread, "id", None)
    if thread_id is None:
        return ()
    cached = _reviewer_cache.get(thread_id)
    if cached is not None:
        return cached[1]
    owner_id = getattr(thread, "owner_id", None)
    last_id = getattr(thread, "last_message_id", None)
    message = None
    if last_id is not None:
        try:
            message = await thread.fetch_message(last_id)
        except discord.NotFound:
            message = None
        except discord.HTTPException as e:
            print(f"Couldn't fetch last message for thread {thread_id}: {e}")
            return ()
        if message is None:
            try:
                async for candidate in thread.history(limit=1):
                    message = candidate
                    break
            except (AttributeError, discord.HTTPException) as e:
                print(f"Couldn't fetch last message for thread {thread_id}: {e}")
                return ()
    if message is None:
        ids = ()
        resolved_id = None
    else:
        ids = _extract_reviewers(message, owner_id)
        resolved_id = getattr(message, "id", None)
    _reviewer_cache[thread_id] = (resolved_id, ids)
    return ids


async def build_forum_list_embeds(guild: discord.Guild) -> list[discord.Embed]:
    """Embeds listing every generated Warframe forum, grouped by category.

    Each category gets its own embed, mirroring the source/replica split. Forums
    are sorted alphabetically within their category and marked Empty when they
    have no threads besides the navigation thread. Non-empty forums show how
    many threads are tagged Warframe.
    """
    entries = []
    for key, record in config["warframe_forums"].items():
        if not isinstance(record, dict) or not record.get("name"):
            continue
        if record.get("test") or record.get("name") == TEST_FORUM_NAME:
            continue
        try:
            forum_id = int(key)
        except (TypeError, ValueError):
            continue
        forum = guild.get_channel(forum_id)
        if isinstance(forum, discord.ForumChannel):
            entries.append((record["name"], forum))
    entries.sort(key=lambda item: item[0].casefold())

    current_ids = {forum.id for _, forum in entries}
    for forum_id in list(_forum_stats):
        if forum_id not in current_ids:
            _forum_stats.pop(forum_id, None)
    for forum_id in list(_forum_threads):
        if forum_id not in current_ids:
            _forum_threads.pop(forum_id, None)

    unknown = [forum for _, forum in entries if forum.id not in _forum_stats]
    active_by_forum: dict[int, list] = {}
    active_ok = False
    if any(forum.id not in _forum_threads for forum in unknown):
        try:
            active_threads = await guild.active_threads()
            active_ok = True
        except (AttributeError, discord.HTTPException):
            active_threads = []
        if active_ok:
            for thread in active_threads:
                parent_id = getattr(thread, "parent_id", None)
                active_by_forum.setdefault(parent_id, []).append(thread)

    for forum in unknown:
        threads = _forum_threads.get(forum.id)
        if threads is None:
            if active_ok:
                active = active_by_forum.get(forum.id, [])
            else:
                active = list(getattr(forum, "threads", None) or [])
            threads = await _load_forum_threads(
                guild, forum, preloaded_active=active
            )
        record = config["warframe_forums"].get(str(forum.id))
        _forum_stats[forum.id] = _compute_forum_stats(
            threads.values(), record if isinstance(record, dict) else {}
        )

    grouped: dict[int | None, list] = {}
    category_by_id: dict[int | None, object] = {}
    for name, forum in entries:
        category_id = getattr(forum, "category_id", None)
        if category_id not in category_by_id:
            category_by_id[category_id] = (
                guild.get_channel(category_id) if category_id is not None else None
            )
        grouped.setdefault(category_id, []).append((name, forum))

    def category_order(category_id: int | None):
        category = category_by_id.get(category_id)
        position = getattr(category, "position", None)
        if position is None:
            position = 10**9
        name = getattr(category, "name", "")
        return (position, str(name).casefold(), category_id or 0)

    embeds = []
    for category_id in sorted(grouped, key=category_order):
        group = sorted(grouped[category_id], key=lambda item: item[0].casefold())
        lines = []
        for _, forum in group:
            line = f"► **<#{forum.id}>**"
            total, builds = _forum_stats.get(forum.id, (0, 0))
            if total <= 0:
                line += " Empty"
            else:
                line += f" {builds} build{'s' if builds != 1 else ''}"
            lines.append(line)
        embeds.append(
            discord.Embed(
                title=NAVIGATION_LIST_TITLE, description="\n".join(lines) or None
            )
        )
    return embeds or [
        discord.Embed(title=NAVIGATION_LIST_TITLE, description=None)
    ]


def _get_guild(bot) -> discord.Guild | None:
    guild_id = config.get("guild_id")
    if guild_id:
        guild = bot.get_guild(guild_id)
        if guild is not None:
            return guild
    guilds = getattr(bot, "guilds", None) or []
    return guilds[0] if guilds else None


def _category_channel_count(guild: discord.Guild, category) -> int:
    return sum(
        1
        for channel in guild.channels
        if getattr(channel, "category_id", None) == getattr(category, "id", None)
    )


def _has_required_tags(forum) -> bool:
    names = {
        getattr(tag, "name", "").casefold()
        for tag in getattr(forum, "available_tags", None) or []
    }
    return all(name.casefold() in names for name in TAG_NAMES)


def _valid_replica_categories(guild: discord.Guild) -> list[discord.CategoryChannel]:
    valid = []
    changed = False
    for category_id in list(config["warframe_replica_category_ids"]):
        category = guild.get_channel(category_id)
        if isinstance(category, discord.CategoryChannel):
            valid.append(category)
        else:
            changed = True
    if changed:
        config["warframe_replica_category_ids"] = [category.id for category in valid]
        save()
    return valid


async def _ensure_replica_category(
    guild: discord.Guild, source: discord.CategoryChannel, index: int
) -> discord.CategoryChannel:
    replicas = _valid_replica_categories(guild)
    while len(replicas) <= index:
        suffix = len(replicas) + 2
        name = f"{source.name} {suffix}"[:100]
        if replicas:
            position = getattr(replicas[-1], "position", source.position) + 1
        else:
            position = source.position + 1
        category = await guild.create_category(
            name,
            overwrites=dict(source.overwrites),
            position=position,
            reason="Create Warframe forums replica category",
        )
        config["warframe_replica_category_ids"].append(category.id)
        save()
        replicas.append(category)
    return replicas[index]


async def _pick_target_category(
    guild: discord.Guild,
    source: discord.CategoryChannel,
    *,
    prefer_source: bool,
    prefer_last_replica: bool,
) -> discord.CategoryChannel:
    if prefer_source:
        if _category_channel_count(guild, source) < CATEGORY_CHANNEL_LIMIT:
            return source
        index = 0
    else:
        replicas = _valid_replica_categories(guild)
        index = len(replicas) - 1 if prefer_last_replica and replicas else 0
    while True:
        category = await _ensure_replica_category(guild, source, index)
        if _category_channel_count(guild, category) < CATEGORY_CHANNEL_LIMIT:
            return category
        index += 1


def _recorded_forums(guild: discord.Guild) -> dict[str, tuple[int, dict]]:
    recorded = {}
    changed = False
    for key, record in list(config["warframe_forums"].items()):
        try:
            forum_id = int(key)
        except (TypeError, ValueError):
            del config["warframe_forums"][key]
            changed = True
            continue
        forum = guild.get_channel(forum_id)
        if (
            isinstance(forum, discord.ForumChannel)
            and isinstance(record, dict)
            and record.get("name")
        ):
            recorded[record["name"]] = (forum_id, record)
        else:
            del config["warframe_forums"][key]
            changed = True
    if changed:
        save()
    return recorded


def _find_existing_forum(
    guild: discord.Guild,
    source: discord.CategoryChannel,
    replicas: list[discord.CategoryChannel],
    name: str,
):
    replica_ids = {category.id for category in replicas}
    for channel in guild.channels:
        if not isinstance(channel, discord.ForumChannel) or channel.name != name:
            continue
        category_id = getattr(channel, "category_id", None)
        if category_id == source.id and _has_required_tags(channel):
            return channel
        if category_id in replica_ids:
            return channel
    return None


async def _ensure_tags(guild: discord.Guild, forum: discord.ForumChannel):
    existing = {
        getattr(tag, "name", "").casefold()
        for tag in getattr(forum, "available_tags", None) or []
    }
    missing = [name for name in TAG_NAMES if name.casefold() not in existing]
    if not missing:
        return forum
    for name in missing:
        await forum.create_tag(
            name=name, reason="Ensure Warframe forum tag"
        )
    try:
        return await guild.fetch_channel(forum.id)
    except (AttributeError, discord.HTTPException):
        return forum


async def _create_forum(
    guild: discord.Guild,
    category: discord.CategoryChannel,
    name: str,
    overwrites,
):
    return await guild.create_forum(
        name=name,
        category=category,
        overwrites=dict(overwrites),
        available_tags=[discord.ForumTag(name=tag_name) for tag_name in TAG_NAMES],
        reason="Create Warframe forum",
    )


async def _ensure_nav_pinned(nav, warframe_name: str):
    try:
        current = nav
        if getattr(current, "archived", False):
            result = await current.edit(
                archived=False, reason="Unarchive Warframe navigation thread"
            )
            if result is not None:
                current = result
        flags = getattr(current, "flags", None)
        if not getattr(flags, "pinned", False):
            result = await current.edit(
                pinned=True, reason="Pin Warframe navigation thread"
            )
            if result is not None:
                current = result
        return current
    except discord.HTTPException as e:
        print(f"Couldn't pin navigation thread for {warframe_name}: {e}")
        return nav


async def _create_nav_thread(forum: discord.ForumChannel, warframe_name: str, embed):
    result = await forum.create_thread(
        name=nav_thread_name(warframe_name),
        embed=embed,
        allowed_mentions=discord.AllowedMentions.none(),
        reason="Create Warframe navigation thread",
    )
    thread = getattr(result, "thread", result)
    return await _ensure_nav_pinned(thread, warframe_name)


async def _find_existing_nav_thread(forum: discord.ForumChannel, warframe_name: str):
    nav_name = nav_thread_name(warframe_name)
    for thread in getattr(forum, "threads", None) or []:
        if thread.name == nav_name:
            return thread
    try:
        active = await forum.guild.active_threads()
    except (AttributeError, discord.HTTPException):
        active = []
    for thread in active:
        if thread.parent_id == forum.id and thread.name == nav_name:
            return thread
    try:
        async for thread in forum.archived_threads(limit=None):
            if thread.name == nav_name:
                return thread
    except (AttributeError, discord.HTTPException):
        pass
    return None


async def _ensure_nav_thread(
    guild: discord.Guild,
    forum: discord.ForumChannel,
    warframe_name: str,
    record: dict,
    *,
    search_existing: bool,
):
    if record.get("navigation_thread_id"):
        return None
    nav = None
    if search_existing:
        nav = await _find_existing_nav_thread(forum, warframe_name)
    if nav is None:
        nav = await _create_nav_thread(
            forum, warframe_name, build_navigation_embed(warframe_name, [])
        )
    _remember_thread(nav, parent_id=forum.id)
    record["navigation_thread_id"] = nav.id
    config["warframe_forums"][str(forum.id)] = record
    save()
    return nav


async def _refresh_forum(
    guild: discord.Guild,
    forum: discord.ForumChannel,
    record: dict,
    *,
    preloaded_active=None,
    force: bool = False,
) -> None:
    warframe_name = record.get("name")
    if not warframe_name:
        return
    threads_by_id = await _load_forum_threads(
        guild, forum, preloaded_active=preloaded_active, force=force
    )
    for thread in threads_by_id.values():
        _remember_thread(thread, parent_id=forum.id)

    all_threads = list(threads_by_id.values())
    nav_name = nav_thread_name(warframe_name)
    nav_id = record.get("navigation_thread_id")
    nav = threads_by_id.get(nav_id) if nav_id else None
    if nav is None:
        for thread in all_threads:
            if thread.name == nav_name:
                nav = thread
                break

    build_threads = [
        thread for thread in all_threads if nav is None or thread.id != nav.id
    ]
    _forum_stats[forum.id] = (
        len(build_threads),
        sum(1 for thread in build_threads if "warframe" in _thread_tags(thread)),
    )

    starter_texts = {}
    reviewer_ids = {}
    for thread in build_threads:
        if "warframe" not in _thread_tags(thread):
            continue
        starter_texts[thread.id] = await _get_starter_text(thread)
        reviewer_ids[thread.id] = await _get_reviewers(thread)

    embed = build_navigation_embed(
        warframe_name,
        build_threads,
        sort_order=getattr(forum, "default_sort_order", None),
        starter_texts=starter_texts,
        reviewer_ids=reviewer_ids,
    )

    if nav is None:
        nav = await _create_nav_thread(forum, warframe_name, embed)
    else:
        nav = await _ensure_nav_pinned(nav, warframe_name)
        try:
            await nav.get_partial_message(nav.id).edit(
                embed=embed, allowed_mentions=discord.AllowedMentions.none()
            )
        except discord.NotFound:
            print(f"Navigation starter message missing for {warframe_name}")
        except discord.HTTPException as e:
            print(f"Couldn't update navigation embed for {warframe_name}: {e}")
    _remember_thread(nav, parent_id=forum.id)

    if record.get("navigation_thread_id") != nav.id:
        record["navigation_thread_id"] = nav.id
        config["warframe_forums"][str(forum.id)] = record
        save()


async def refresh_forum(bot, forum_id: int) -> None:
    guild = _get_guild(bot)
    if guild is None:
        return
    record = config["warframe_forums"].get(str(forum_id))
    forum = guild.get_channel(forum_id)
    if not isinstance(record, dict) or not isinstance(forum, discord.ForumChannel):
        return
    previous = _forum_stats.get(forum_id)
    await _refresh_forum(guild, forum, record)
    if _forum_stats.get(forum_id) != previous:
        schedule_navigation_post(bot)


def _update_status(**changes) -> None:
    status = config.get("warframe_sync_status")
    if not isinstance(status, dict):
        status = {}
    status.update(changes)
    config["warframe_sync_status"] = status


async def _sync_forums(bot) -> None:
    global _base_warframe_names
    source_id = config.get("warframe_source_category_id")
    if not source_id:
        return
    guild = _get_guild(bot)
    if guild is None:
        return
    _update_status(running=True, current="", error=None)
    save()
    try:
        names = await fetch_base_warframes()
    except (aiohttp.ClientError, ValueError, IndexError, lzma.LZMAError, TimeoutError) as e:
        print(f"Warframe export fetch failed: {e!r}")
        _update_status(
            running=False, current="", error=f"Couldn't fetch the Warframe list: {e}"
        )
        save()
        return
    if not names:
        _update_status(
            running=False, current="", error="The Warframe export returned no Warframes."
        )
        save()
        return
    _base_warframe_names = list(names)
    source = guild.get_channel(source_id)
    if not isinstance(source, discord.CategoryChannel):
        _update_status(
            running=False,
            current="",
            error="The configured source category no longer exists.",
        )
        save()
        return

    recorded = _recorded_forums(guild)
    missing = [name for name in names if name not in recorded]
    initialized = bool(config.get("warframe_initial_setup_done"))
    source_half = set()
    if not initialized:
        split = (len(names) + 1) // 2
        source_half = set(names[:split])
    _update_status(
        running=True,
        total=len(names),
        done=len(names) - len(missing),
        current=missing[0] if missing else "",
        error=None,
    )
    save()

    for name in names:
        if name not in recorded:
            continue
        forum_id, record = recorded[name]
        if record.get("navigation_thread_id"):
            continue
        forum = guild.get_channel(forum_id)
        if not isinstance(forum, discord.ForumChannel):
            continue
        _update_status(current=name)
        save()
        await _ensure_nav_thread(
            guild, forum, name, record, search_existing=True
        )
        await _refresh_forum(guild, forum, record)

    base_done = len(names) - len(missing)
    for offset, name in enumerate(missing, start=1):
        _update_status(current=name)
        save()
        prefer_source = (not initialized) and name in source_half
        replicas = _valid_replica_categories(guild)
        existing = _find_existing_forum(guild, source, replicas, name)
        adopted = existing is not None
        if existing is not None:
            forum = await _ensure_tags(guild, existing)
        else:
            category = await _pick_target_category(
                guild,
                source,
                prefer_source=prefer_source,
                prefer_last_replica=initialized,
            )
            forum = await _create_forum(guild, category, name, source.overwrites)
        key = str(forum.id)
        record = config["warframe_forums"].get(key)
        if not isinstance(record, dict):
            record = {"name": name, "navigation_thread_id": None}
            config["warframe_forums"][key] = record
            save()
        else:
            record["name"] = name
        await _ensure_nav_thread(
            guild, forum, name, record, search_existing=adopted
        )
        if adopted:
            await _refresh_forum(guild, forum, record)
        _update_status(done=base_done + offset, current="", error=None)
        save()

    if not initialized:
        current = _recorded_forums(guild)
        if all(name in current for name in names):
            config["warframe_initial_setup_done"] = True
            save()
    _update_status(
        running=False, total=len(names), done=len(names), current="", error=None
    )
    save()
    schedule_navigation_post(bot)


async def _refresh_all_forums(bot) -> None:
    guild = _get_guild(bot)
    if guild is None:
        return
    try:
        active_all = await guild.active_threads()
    except (AttributeError, discord.HTTPException) as e:
        print(f"Couldn't fetch active threads: {e}")
        active_all = None
    by_forum: dict[int, list] = {}
    if active_all is not None:
        for thread in active_all:
            by_forum.setdefault(getattr(thread, "parent_id", None), []).append(thread)

    stats_changed = False
    for key in list(config["warframe_forums"]):
        record = config["warframe_forums"].get(key)
        if not isinstance(record, dict):
            continue
        try:
            forum_id = int(key)
        except (TypeError, ValueError):
            continue
        forum = guild.get_channel(forum_id)
        if not isinstance(forum, discord.ForumChannel):
            continue
        if active_all is None:
            active = list(getattr(forum, "threads", None) or [])
        else:
            active = by_forum.get(forum_id, [])
        previous = _forum_stats.get(forum_id)
        try:
            await _refresh_forum(
                guild, forum, record, preloaded_active=active, force=True
            )
        except asyncio.CancelledError:
            raise
        except Exception as e:
            print(f"Warframe navigation refresh failed for {key}: {e!r}")
            continue
        if _forum_stats.get(forum_id) != previous:
            stats_changed = True
    if stats_changed:
        schedule_navigation_post(bot)


async def update_navigation_post(bot) -> None:
    """Post or edit the channel embed listing all generated Warframe forums."""
    channel_id = config.get("warframe_navigation_channel_id")
    if not channel_id:
        return
    guild = _get_guild(bot)
    if guild is None:
        return
    channel = guild.get_channel(channel_id)
    if channel is None:
        return
    embeds = await build_forum_list_embeds(guild)
    message_id = config.get("warframe_navigation_message_id")
    if message_id:
        try:
            await channel.get_partial_message(message_id).edit(
                embeds=embeds, allowed_mentions=discord.AllowedMentions.none()
            )
            return
        except discord.NotFound:
            config["warframe_navigation_message_id"] = None
            save()
        except discord.HTTPException as e:
            print(f"Warframe navigation post edit failed: {e}")
            return
    try:
        message = await channel.send(
            embeds=embeds, allowed_mentions=discord.AllowedMentions.none()
        )
    except discord.HTTPException as e:
        print(f"Warframe navigation post failed: {e}")
        return
    config["warframe_navigation_message_id"] = message.id
    save()


_navigation_post_needed = False
_navigation_post_task: asyncio.Task | None = None


async def _navigation_post_worker(bot) -> None:
    global _navigation_post_needed, _navigation_post_task
    try:
        while _navigation_post_needed:
            _navigation_post_needed = False
            try:
                await update_navigation_post(bot)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                print(f"Warframe navigation post update failed: {e!r}")
    finally:
        if _navigation_post_task is asyncio.current_task():
            _navigation_post_task = None


def schedule_navigation_post(bot) -> None:
    global _navigation_post_needed, _navigation_post_task
    if not config.get("warframe_navigation_channel_id"):
        return
    _navigation_post_needed = True
    if _navigation_post_task is None or _navigation_post_task.done():
        _navigation_post_task = asyncio.create_task(_navigation_post_worker(bot))


_resync_needed = False
_refresh_all_needed = False
_worker_task: asyncio.Task | None = None


def _is_transient_sync_error(error: Exception) -> bool:
    if isinstance(error, discord.RateLimited):
        return True
    if isinstance(error, discord.HTTPException):
        return getattr(error, "status", 0) >= 500 or getattr(error, "status", 0) == 429
    return isinstance(error, (aiohttp.ClientError, TimeoutError, ConnectionError))


async def _sync_worker(bot) -> None:
    global _resync_needed, _refresh_all_needed, _worker_task
    try:
        while _resync_needed or _refresh_all_needed:
            resync = _resync_needed
            refresh_all = _refresh_all_needed
            _resync_needed = False
            _refresh_all_needed = False
            if resync:
                delays = list(SYNC_RETRY_DELAYS)
                while True:
                    try:
                        await _sync_forums(bot)
                        break
                    except asyncio.CancelledError:
                        raise
                    except Exception as e:
                        if _is_transient_sync_error(e) and delays:
                            delay = delays.pop(0)
                            print(
                                "Warframe forum sync transient error; retrying in "
                                f"{delay}s: {e!r}"
                            )
                            _update_status(running=True, error=None)
                            save()
                            await asyncio.sleep(delay)
                            continue
                        print(f"Warframe forum sync failed: {e!r}")
                        _update_status(running=False, current="", error=str(e))
                        save()
                        break
            if refresh_all:
                try:
                    await _refresh_all_forums(bot)
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    print(f"Warframe navigation refresh failed: {e!r}")
    finally:
        if _worker_task is asyncio.current_task():
            _worker_task = None


def schedule_sync(bot, *, refresh_all: bool = False) -> None:
    """Queue the background Warframe forum sync (and optional full nav refresh)."""
    global _resync_needed, _refresh_all_needed, _worker_task
    if not config.get("warframe_source_category_id"):
        return
    _resync_needed = True
    if refresh_all:
        _refresh_all_needed = True
    if _worker_task is None or _worker_task.done():
        _worker_task = asyncio.create_task(_sync_worker(bot))


async def sync_permissions(bot) -> None:
    """Re-copy the source category's permissions onto replicas and generated forums."""
    source_id = config.get("warframe_source_category_id")
    if not source_id:
        return
    guild = _get_guild(bot)
    if guild is None:
        return
    source = guild.get_channel(source_id)
    if not isinstance(source, discord.CategoryChannel):
        return
    overwrites = dict(source.overwrites)
    for category_id in list(config["warframe_replica_category_ids"]):
        category = guild.get_channel(category_id)
        if (
            isinstance(category, discord.CategoryChannel)
            and category.overwrites != overwrites
        ):
            try:
                await category.edit(
                    overwrites=overwrites,
                    reason="Sync Warframe forum permissions with source category",
                )
            except discord.HTTPException as e:
                print(f"Couldn't sync category {category_id}: {e}")
    for key in list(config["warframe_forums"]):
        try:
            forum_id = int(key)
        except (TypeError, ValueError):
            continue
        forum = guild.get_channel(forum_id)
        if (
            isinstance(forum, discord.ForumChannel)
            and forum.overwrites != overwrites
        ):
            try:
                await forum.edit(
                    overwrites=overwrites,
                    reason="Sync Warframe forum permissions with source category",
                )
            except discord.HTTPException as e:
                print(f"Couldn't sync forum {forum_id}: {e}")


_permissions_needed = False
_permissions_task: asyncio.Task | None = None


async def _permissions_worker(bot) -> None:
    global _permissions_needed, _permissions_task
    try:
        while _permissions_needed:
            _permissions_needed = False
            try:
                await sync_permissions(bot)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                print(f"Warframe permission sync failed: {e!r}")
    finally:
        if _permissions_task is asyncio.current_task():
            _permissions_task = None


def schedule_permissions_sync(bot) -> None:
    global _permissions_needed, _permissions_task
    _permissions_needed = True
    if _permissions_task is None or _permissions_task.done():
        _permissions_task = asyncio.create_task(_permissions_worker(bot))


_refresh_tasks: dict[int, asyncio.Task] = {}
_refresh_dirty: set[int] = set()


async def _refresh_worker(bot, forum_id: int) -> None:
    try:
        await asyncio.sleep(REFRESH_DEBOUNCE)
        while forum_id in _refresh_dirty:
            _refresh_dirty.discard(forum_id)
            try:
                await refresh_forum(bot, forum_id)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                print(
                    f"Warframe navigation refresh failed for forum {forum_id}: {e!r}"
                )
    finally:
        _refresh_tasks.pop(forum_id, None)
        current = asyncio.current_task()
        if forum_id in _refresh_dirty and not (current and current.cancelling()):
            schedule_refresh(bot, forum_id)


def schedule_refresh(bot, forum_id: int) -> None:
    if str(forum_id) not in config["warframe_forums"]:
        return
    _refresh_dirty.add(forum_id)
    task = _refresh_tasks.get(forum_id)
    if task is None or task.done():
        _refresh_tasks[forum_id] = asyncio.create_task(
            _refresh_worker(bot, forum_id)
        )


def handle_thread_event(
    bot, thread, *, created: bool = False, deleted: bool = False
) -> None:
    parent_id = getattr(thread, "parent_id", None)
    if parent_id is None:
        return
    record = config["warframe_forums"].get(str(parent_id))
    if not isinstance(record, dict):
        return
    if _is_nav_thread(thread, record):
        return
    thread_id = getattr(thread, "id", None)
    tags = _thread_tags(thread)
    if not tags:
        tags = _thread_tags_cache.get(thread_id, set())
    is_build = "warframe" in tags
    forum_cache = _forum_threads.get(parent_id)
    was_cached = forum_cache is not None and thread_id in forum_cache
    if created:
        _remember_thread(thread, parent_id=parent_id)
        if not was_cached:
            _update_forum_stats(parent_id, 1, 1 if is_build else 0)
        schedule_navigation_post(bot)
    elif deleted:
        _forget_thread(thread_id)
        if was_cached:
            _update_forum_stats(parent_id, -1, -1 if is_build else 0)
        schedule_navigation_post(bot)
    schedule_refresh(bot, parent_id)


def handle_thread_update(bot, before, after) -> None:
    old_parent = getattr(before, "parent_id", None)
    new_parent = getattr(after, "parent_id", None)
    thread_id = getattr(after, "id", None) or getattr(before, "id", None)
    old_record = (
        config["warframe_forums"].get(str(old_parent))
        if old_parent is not None
        else None
    )
    new_record = (
        config["warframe_forums"].get(str(new_parent))
        if new_parent is not None
        else None
    )
    if not isinstance(old_record, dict):
        old_record = None
    if not isinstance(new_record, dict):
        new_record = None
    if old_parent is not None and old_parent != new_parent:
        if old_record is not None:
            old_cache = _forum_threads.get(old_parent)
            was_in_old = old_cache is not None and thread_id in old_cache
            old_build = "warframe" in _thread_tags(before)
            if (
                not _is_nav_thread(before, old_record)
                and (old_cache is None or was_in_old)
            ):
                _update_forum_stats(old_parent, -1, -1 if old_build else 0)
                schedule_navigation_post(bot)
            for cached in _forum_threads.values():
                cached.pop(thread_id, None)
            schedule_refresh(bot, old_parent)
        if new_record is None:
            _forget_thread(thread_id)
            return
    if new_record is not None:
        if _is_nav_thread(after, new_record):
            _remember_thread(after, parent_id=new_parent)
            if (
                getattr(after, "archived", False)
                or not getattr(getattr(after, "flags", None), "pinned", False)
            ):
                schedule_refresh(bot, new_parent)
            return
        new_cache = _forum_threads.get(new_parent)
        already_in_new = new_cache is not None and thread_id in new_cache
        same_parent = old_parent == new_parent
        if same_parent:
            old_build = "warframe" in _thread_tags(before)
        else:
            old_build = False
        new_build = "warframe" in _thread_tags(after)
        _remember_thread(after, parent_id=new_parent)
        if same_parent:
            if old_build != new_build:
                _update_forum_stats(
                    new_parent, 0, (1 if new_build else 0) - (1 if old_build else 0)
                )
                schedule_navigation_post(bot)
        elif not already_in_new:
            _update_forum_stats(new_parent, 1, 1 if new_build else 0)
            schedule_navigation_post(bot)
        schedule_refresh(bot, new_parent)
        return


def _message_thread_parent(thread) -> int | None:
    parent_id = getattr(thread, "parent_id", None)
    if parent_id is None:
        return None
    record = config["warframe_forums"].get(str(parent_id))
    if not isinstance(record, dict) or _is_nav_thread(thread, record):
        return None
    return parent_id


def handle_message(bot, message) -> None:
    channel = getattr(message, "channel", None)
    if not isinstance(channel, discord.Thread):
        return
    parent_id = _message_thread_parent(channel)
    if parent_id is None:
        return
    thread_id = getattr(channel, "id", None)
    message_id = getattr(message, "id", None)
    if thread_id is None or message_id is None:
        return
    _remember_thread(channel, parent_id=parent_id)
    owner_id = getattr(channel, "owner_id", None)
    tags = _thread_tags(channel)
    if not tags:
        tags = _thread_tags_cache.get(thread_id, set())
    is_warframe = "warframe" in tags
    if message_id == thread_id:
        if is_warframe:
            _starter_cache[thread_id] = _flavour_text(
                getattr(message, "content", None)
            )
            _reviewer_cache[thread_id] = (
                message_id,
                _extract_reviewers(message, owner_id),
            )
            schedule_refresh(bot, parent_id)
        else:
            _starter_cache.pop(thread_id, None)
        return
    _reviewer_cache[thread_id] = (
        message_id,
        _extract_reviewers(message, owner_id),
    )
    if is_warframe:
        schedule_refresh(bot, parent_id)


def handle_message_edit(bot, before, after) -> None:
    channel = getattr(after, "channel", None)
    if not isinstance(channel, discord.Thread):
        return
    parent_id = _message_thread_parent(channel)
    if parent_id is None:
        return
    thread_id = getattr(channel, "id", None)
    message_id = getattr(after, "id", None)
    if thread_id is None or message_id is None:
        return
    _remember_thread(channel, parent_id=parent_id)
    owner_id = getattr(channel, "owner_id", None)
    tags = _thread_tags(channel)
    if not tags:
        tags = _thread_tags_cache.get(thread_id, set())
    is_warframe = "warframe" in tags
    if message_id == thread_id:
        if not is_warframe:
            _starter_cache.pop(thread_id, None)
            return
        text = _flavour_text(getattr(after, "content", None))
        if _starter_cache.get(thread_id, _UNSET) != text:
            _starter_cache[thread_id] = text
            schedule_refresh(bot, parent_id)
    cached = _reviewer_cache.get(thread_id)
    if cached is not None and cached[0] == message_id:
        ids = _extract_reviewers(after, owner_id)
        if ids != cached[1]:
            _reviewer_cache[thread_id] = (message_id, ids)
            if is_warframe:
                schedule_refresh(bot, parent_id)


def handle_raw_message_delete(bot, payload) -> None:
    thread_id = getattr(payload, "channel_id", None)
    message_id = getattr(payload, "message_id", None)
    if thread_id is None or message_id is None:
        return
    parent_id = _thread_parents.get(thread_id)
    if parent_id is None or str(parent_id) not in config["warframe_forums"]:
        return
    tags = _thread_tags_cache.get(thread_id)
    affects_navigation = tags is None or "warframe" in tags
    needs_refresh = False
    if message_id == thread_id:
        _starter_cache.pop(thread_id, None)
        if affects_navigation:
            needs_refresh = True
    cached = _reviewer_cache.get(thread_id)
    if cached is not None and cached[0] == message_id:
        _reviewer_cache.pop(thread_id, None)
        if affects_navigation:
            needs_refresh = True
    if needs_refresh:
        schedule_refresh(bot, parent_id)


async def handle_raw_message_edit(bot, payload) -> None:
    # on_message_edit only fires for messages in discord.py's cache. Starter and
    # last messages loaded before a restart aren't cached, so fetch those edits.
    if getattr(payload, "cached_message", None) is not None:
        return
    thread_id = getattr(payload, "channel_id", None)
    message_id = getattr(payload, "message_id", None)
    if thread_id is None or message_id is None:
        return
    parent_id = _thread_parents.get(thread_id)
    if parent_id is None or str(parent_id) not in config["warframe_forums"]:
        return
    cached = _reviewer_cache.get(thread_id)
    if message_id != thread_id and not (
        cached is not None and cached[0] == message_id
    ):
        return
    tags = _thread_tags_cache.get(thread_id)
    if tags is not None and "warframe" not in tags:
        return
    thread = _forum_threads.get(parent_id, {}).get(thread_id)
    if thread is None:
        return
    try:
        message = await thread.fetch_message(message_id)
    except discord.HTTPException:
        return
    handle_message_edit(bot, message, message)


async def warframe_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[discord.app_commands.Choice[str]]:
    current = current.casefold()
    names = set(_base_warframe_names)
    for record in config["warframe_forums"].values():
        if isinstance(record, dict) and isinstance(record.get("name"), str):
            names.add(record["name"])
    matches = [
        discord.app_commands.Choice(name=name, value=name)
        for name in sorted(names)
        if current in name.casefold()
    ]
    matches.sort(key=lambda choice: not choice.name.casefold().startswith(current))
    return matches[:25]


def resolve_warframe_forum(name: str) -> tuple[str, int] | None:
    query = name.strip().casefold()
    if not query:
        return None
    for key, record in config["warframe_forums"].items():
        if not isinstance(record, dict):
            continue
        forum_name = record.get("name")
        if not isinstance(forum_name, str) or forum_name.casefold() != query:
            continue
        try:
            forum_id = int(key)
        except (TypeError, ValueError):
            continue
        return forum_name, forum_id
    return None


def handle_channel_update(bot, before, after) -> None:
    source_id = config.get("warframe_source_category_id")
    if not source_id or getattr(after, "id", None) != source_id:
        return
    if getattr(before, "overwrites", None) == getattr(after, "overwrites", None):
        return
    schedule_permissions_sync(bot)


class WarframeForumsSetupView(AdminOnlyView):
    """Setup page: pick the source category and generate the Warframe forums."""

    def __init__(self, guild: discord.Guild):
        super().__init__(timeout=1800)
        self.guild = guild
        current = None
        if config.get("warframe_source_category_id"):
            current = guild.get_channel(config["warframe_source_category_id"])
        self.category_select = discord.ui.ChannelSelect(
            placeholder="Category for the first half of the Warframe forums",
            channel_types=[discord.ChannelType.category],
            min_values=1,
            max_values=1,
            row=0,
            default_values=[current] if current is not None else [],
        )
        self.category_select.callback = self._ack
        self.add_item(self.category_select)
        nav_channel = None
        if config.get("warframe_navigation_channel_id"):
            nav_channel = guild.get_channel(config["warframe_navigation_channel_id"])
        self.navigation_select = discord.ui.ChannelSelect(
            placeholder="Navigation channel for the Warframe forum list",
            channel_types=[discord.ChannelType.text, discord.ChannelType.news],
            min_values=1,
            max_values=1,
            row=1,
            default_values=[nav_channel] if nav_channel is not None else [],
        )
        self.navigation_select.callback = self._ack
        self.add_item(self.navigation_select)

    async def _ack(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()

    def content(self) -> str:
        lines = [
            "**Warframe forums setup** — pick the source category for the first half "
            "of the Warframe forums (the bot creates a permissions replica for the "
            "other half) and the Navigation channel for the forum list embed."
        ]
        nav_channel = None
        if config.get("warframe_navigation_channel_id"):
            nav_channel = self.guild.get_channel(
                config["warframe_navigation_channel_id"]
            )
        if nav_channel is not None:
            lines.append(f"Navigation channel: {nav_channel.mention}")
        source = None
        if config.get("warframe_source_category_id"):
            source = self.guild.get_channel(config["warframe_source_category_id"])
        if isinstance(source, discord.CategoryChannel):
            lines.append(f"Configured category: {source.mention}")
            replicas = []
            for category_id in config.get("warframe_replica_category_ids", []):
                category = self.guild.get_channel(category_id)
                if isinstance(category, discord.CategoryChannel):
                    replicas.append(category)
            if replicas:
                lines.append(
                    "Replica categories: " + ", ".join(cat.mention for cat in replicas)
                )
            lines.append(
                f"Generated forums: {len(config.get('warframe_forums', {}))}"
            )
            status = config.get("warframe_sync_status") or {}
            if status.get("running"):
                text = (
                    f"Generation in progress: {status.get('done', 0)}/"
                    f"{status.get('total', 0)}"
                )
                if status.get("current"):
                    text += f" — creating **{status['current']}**"
                lines.append(text)
            elif status.get("error"):
                lines.append(f"Last generation error: {status['error']}")
        return "\n".join(lines)

    @discord.ui.button(label="← Back", style=discord.ButtonStyle.grey, row=2)
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        from views import SetupMenuView

        await interaction.response.edit_message(
            content="**Setup** — what do you want to configure?",
            view=SetupMenuView(self.guild),
        )

    @discord.ui.button(
        label="Generate test forum", style=discord.ButtonStyle.blurple, row=3
    )
    async def generate_test_forum(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        choices = self.category_select.values or self.category_select.default_values
        if not choices:
            await interaction.response.send_message(
                "Pick a category first.", ephemeral=True
            )
            return
        category = self.guild.get_channel(choices[0].id)
        if not isinstance(category, discord.CategoryChannel):
            await interaction.response.send_message(
                "That category no longer exists — pick it again.", ephemeral=True
            )
            return
        await interaction.response.defer(ephemeral=True)
        test_name = TEST_FORUM_NAME
        forum = next(
            (
                channel
                for channel in self.guild.channels
                if isinstance(channel, discord.ForumChannel)
                and channel.category_id == category.id
                and channel.name == test_name
            ),
            None,
        )
        try:
            if forum is None:
                forum = await _create_forum(
                    self.guild, category, test_name, category.overwrites
                )
            else:
                forum = await _ensure_tags(self.guild, forum)
            record = config["warframe_forums"].get(str(forum.id))
            if not isinstance(record, dict):
                record = {
                    "name": test_name,
                    "navigation_thread_id": None,
                    "test": True,
                }
                config["warframe_forums"][str(forum.id)] = record
                save()
            else:
                record["name"] = test_name
                record["test"] = True
                save()
            await _refresh_forum(self.guild, forum, record)
        except discord.HTTPException as e:
            await interaction.followup.send(
                f"Couldn't create the test forum: {e}", ephemeral=True
            )
            return
        schedule_navigation_post(interaction.client)
        nav_id = record.get("navigation_thread_id")
        nav_link = f"<#{nav_id}>" if nav_id else "the navigation thread"
        await interaction.followup.send(
            f"Created test forum {forum.mention} with pinned {nav_link}.",
            ephemeral=True,
        )

    @discord.ui.button(
        label="Save & generate", style=discord.ButtonStyle.green, row=2
    )
    async def save(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        choices = self.category_select.values or self.category_select.default_values
        if not choices:
            await interaction.response.send_message(
                "Pick a category first.", ephemeral=True
            )
            return
        category = self.guild.get_channel(choices[0].id)
        if not isinstance(category, discord.CategoryChannel):
            await interaction.response.send_message(
                "That category no longer exists — pick it again.", ephemeral=True
            )
            return
        nav_choices = (
            self.navigation_select.values or self.navigation_select.default_values
        )
        if not nav_choices:
            await interaction.response.send_message(
                "Pick a navigation channel first.", ephemeral=True
            )
            return
        navigation_channel = self.guild.get_channel(nav_choices[0].id)
        if navigation_channel is None:
            await interaction.response.send_message(
                "That navigation channel no longer exists — pick it again.",
                ephemeral=True,
            )
            return
        current_id = config.get("warframe_source_category_id")
        current = self.guild.get_channel(current_id) if current_id else None
        if current_id and current is not None and category.id != current_id:
            await interaction.response.send_message(
                f"Warframe forums are already set up under {current.mention}. "
                "The category can't be changed from here.",
                ephemeral=True,
            )
            return
        old_nav_channel_id = config.get("warframe_navigation_channel_id")
        old_nav_message_id = config.get("warframe_navigation_message_id")
        if current_id != category.id:
            used = _category_channel_count(self.guild, category)
            if used + MIN_SOURCE_SLOTS > CATEGORY_CHANNEL_LIMIT:
                await interaction.response.send_message(
                    f"That category has {used} channel(s); the first half of the "
                    f"Warframe forums needs {MIN_SOURCE_SLOTS} free slots "
                    f"({CATEGORY_CHANNEL_LIMIT} max per category). Pick a category "
                    f"with at least {MIN_SOURCE_SLOTS} free slots.",
                    ephemeral=True,
                )
                return
            config["warframe_source_category_id"] = category.id
            config["warframe_replica_category_ids"] = []
            config["warframe_forums"] = {}
            config["warframe_initial_setup_done"] = False
            config["warframe_sync_status"] = {
                "running": False,
                "total": 0,
                "done": 0,
                "current": "",
                "error": None,
            }
        nav_changed = old_nav_channel_id != navigation_channel.id
        config["warframe_navigation_channel_id"] = navigation_channel.id
        if nav_changed:
            config["warframe_navigation_message_id"] = None
        save()
        schedule_sync(interaction.client)
        schedule_navigation_post(interaction.client)
        await interaction.response.edit_message(
            content=(
                self.content()
                + "\n\n⏳ Generation is running in the background. "
                "Reopen this page to check progress."
            ),
            view=WarframeForumsSetupView(self.guild),
        )
        if nav_changed and old_nav_channel_id and old_nav_message_id:
            old_nav_channel = self.guild.get_channel(old_nav_channel_id)
            if old_nav_channel is not None:
                try:
                    await old_nav_channel.get_partial_message(old_nav_message_id).delete()
                except discord.HTTPException:
                    pass
