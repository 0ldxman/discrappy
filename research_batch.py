"""Lossless textual projections of locally stored research evidence.

Only the presentation is compacted; the existing immutable snapshots,
source windows and analysis checkpoints are never updated by these tools.
"""
from __future__ import annotations

import json
from typing import Any

import discord_reader as reader
from research_db import db, session

DEFAULT_MAX_CHARS = 24000
MAX_MESSAGES = 200
EXCLUDED = {"guild_id", "url", "author", "mentions"}
CORE = {"id", "channel_id", "timestamp", "content"}

def _json_size(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")))

def _person_ref(people: list[dict], person: dict) -> int:
    # Preserve snapshot-specific names, including changes to the same user's
    # display name. Archive bot and original mentioned speaker stay distinct.
    try:
        return people.index(person)
    except ValueError:
        people.append(person)
        return len(people) - 1

def _compact(message: dict, people: list[dict]) -> dict:
    item = {key: message[key] for key in ("id", "channel_id", "timestamp")}
    item["content"] = message.get("content", "")
    item["author_ref"] = _person_ref(people, message.get("author") or {})
    if message.get("mentions"):
        item["mention_refs"] = [_person_ref(people, person) for person in message["mentions"]]
    # Keep nonempty evidence metadata verbatim (embeds, attachments, replies,
    # poll, sticker, edit time, roles, etc.). Only routine empty fields vanish.
    for key, value in message.items():
        if key not in EXCLUDED | CORE and value not in (None, False, "", [], {}):
            item[key] = value
    return item

def _response(guild_id, items, people, incomplete, more, over_budget=False):
    last = items[-1]["id"] if items else None
    return {
        "guild_id": guild_id, "items": items, "people": people,
        "has_more": more, "next_after_id": last if more else None,
        "last_message_id": last, "incomplete_sources": incomplete,
        "over_budget": over_budget,
        "note": "UTC отправки, не даты лора. people — индексы с 0: author_ref и mention_refs. Ссылка https://discord.com/channels/{guild_id}/{channel_id}/{id}. Пустые служебные поля опущены; точный снимок — research_message_details. При добавлении ранних сообщений перечитайте диапазон."
    }

def research_batch(session_id: str, after_message_id: str | None = None,
                   limit: int = MAX_MESSAGES, max_chars: int = DEFAULT_MAX_CHARS) -> dict[str, Any]:
    """Return up to 200 preserved messages, bounded by compact JSON size.

    A single item may exceed the requested budget: it is returned whole and
    explicitly flagged rather than silently skipped or truncated.
    """
    reader.bounded(limit, 1, MAX_MESSAGES)
    reader.bounded(max_chars, 4000, 40000)
    key = reader.snowflake(after_message_id).zfill(20) if after_message_id else ""
    with db() as c:
        s = session(c, session_id)
        rows = c.execute(
            "SELECT message_id,snapshot_json FROM research_messages "
            "WHERE session_id=? AND sort_key>? ORDER BY sort_key LIMIT ?",
            (session_id, key, limit + 1)).fetchall()
        incomplete = c.execute(
            "SELECT count(*) FROM research_sources WHERE session_id=? AND status!='complete'",
            (session_id,)).fetchone()[0]
    return pack_rows(s["guild_id"], rows, incomplete, limit, max_chars)

def pack_rows(guild_id, rows, incomplete, limit, max_chars):
    items: list[dict] = []
    people: list[dict] = []
    result = _response(guild_id, items, people, incomplete, False)
    for index, row in enumerate(rows[:limit]):
        trial_people = people.copy()
        trial_item = _compact(json.loads(row["snapshot_json"]), trial_people)
        trial_items = items + [trial_item]
        trial = _response(guild_id, trial_items, trial_people, incomplete, index + 1 < len(rows))
        if _json_size(trial) > max_chars:
            if items:
                # The last accepted response already has has_more=True and
                # points only to evidence actually returned.
                break
            trial["over_budget"] = True
            return trial
        items, people, result = trial_items, trial_people, trial
    return result

def research_message_details(session_id: str, message_id: str) -> dict[str, Any]:
    """Retrieve the exact saved snapshot, without requesting live Discord."""
    mid = reader.snowflake(message_id)
    with db() as c:
        session(c, session_id)
        row = c.execute(
            "SELECT snapshot_json FROM research_messages WHERE session_id=? AND message_id=?",
            (session_id, mid)).fetchone()
        if not row:
            raise ValueError("Сообщение не сохранено в этом исследовании.")
    return json.loads(row["snapshot_json"])
