"""Read-only live Discord navigation. No database or OpenAI API."""
from __future__ import annotations

import os
import re
from datetime import datetime, timezone
from typing import Any

import httpx
import discord_rest as rest

THREAD_TYPES = {10, 11, 12}
CHANNEL_TYPES = rest.TEXT_CHANNEL_TYPES | rest.FORUM_TYPES | {4}
NAMES = {**rest.CHANNEL_TYPE_NAMES, 4: "category"}


def snowflake(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]{0,19}", value):
        raise ValueError("ID должен быть строкой Discord Snowflake.")
    if int(value) >= 2**64:
        raise ValueError("Некорректный Discord ID.")
    return value


def date_id(value: str) -> int:
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return max(0, rest.datetime_to_snowflake(dt))


def bounded(value: int, low: int, high: int) -> int:
    if not low <= value <= high:
        raise ValueError(f"Допустимый диапазон: {low}–{high}.")
    return value


def configured_guilds() -> set[str]:
    return {snowflake(x.strip()) for x in os.environ.get("ECLIPSE_GUILD_IDS", "").split(",") if x.strip()}


def allowed_guild(guild_id: str) -> str:
    guild_id = snowflake(guild_id)
    if guild_id not in configured_guilds():
        raise PermissionError("Сервер не входит в разрешённую область Eclipse.")
    return guild_id


async def request(path: str, **params: Any) -> Any:
    token = os.environ.get("ECLIPSE_DISCORD_TOKEN", "").strip()
    if not token or not configured_guilds():
        raise PermissionError("Discord не настроен: необходимы токен бота и разрешённые серверы.")
    # Existing Discrappy request helper handles 429 and Discord errors.
    # Limit parallel calls at the MCP server/Discord API rather than bulk downloading.
    async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
        try:
            return await rest._get(client, token, path, **{k:v for k,v in params.items() if v is not None})
        except httpx.HTTPStatusError as exc:
            raise RuntimeError(f"Discord API: HTTP {exc.response.status_code}") from None
        except httpx.RequestError:
            raise RuntimeError("Discord API временно недоступен.") from None


async def channel(channel_id: str, *, readable: bool = False) -> dict[str, Any]:
    ch = await request(f"/channels/{snowflake(channel_id)}")
    if ch.get("guild_id") not in configured_guilds():
        raise PermissionError("Канал не входит в разрешённые серверы.")
    if readable and ch.get("type") not in rest.TEXT_CHANNEL_TYPES:
        raise ValueError("Этот канал не содержит непосредственно сообщений. Выберите его ветку.")
    return ch


def channel_view(ch: dict) -> dict[str, Any]:
    kind = ch.get("type")
    obj = {k:ch[k] for k in ("id","guild_id","name","type","parent_id","position","topic","last_message_id",
        "nsfw","message_count","total_message_sent","applied_tags","available_tags") if k in ch}
    obj.update(type_name=NAMES.get(kind, str(kind)), readable=kind in rest.TEXT_CHANNEL_TYPES)
    if kind in THREAD_TYPES:
        obj["thread_metadata"] = ch.get("thread_metadata", {})
    return obj


def message_view(msg: dict, guild_id: str) -> dict[str, Any]:
    # Preserve text, markup, embeds and attachments, but not unrelated user profiles
    # or the contents of referenced messages in other channels.
    obj = {k:msg[k] for k in ("id","channel_id","timestamp","edited_timestamp","content","type",
        "embeds","attachments","sticker_items","webhook_id","pinned","mention_everyone","mention_roles",
        "message_reference","flags","poll") if k in msg}
    auth = msg.get("author") or {}
    obj["author"] = {k:auth[k] for k in ("id","username","global_name","bot") if k in auth}
    obj["mentions"] = [{k:u[k] for k in ("id","username","global_name") if k in u}
        for u in msg.get("mentions", [])]
    interaction = msg.get("interaction_metadata") or msg.get("interaction") or {}
    if interaction:
        user = interaction.get("user") or {}
        obj["interaction_author"] = {k:user[k] for k in ("id","username","global_name") if k in user}
    obj["guild_id"] = guild_id
    obj["url"] = f"https://discord.com/channels/{guild_id}/{msg['channel_id']}/{msg['id']}"
    return obj


async def list_servers() -> dict[str, Any]:
    data = await request("/users/@me/guilds")
    return {"items":[{"id":g["id"],"name":g.get("name")} for g in data if g["id"] in configured_guilds()]}


async def list_channels(guild_id: str, offset: int = 0, limit: int = 100) -> dict[str, Any]:
    guild_id = allowed_guild(guild_id)
    bounded(offset,0,100000); bounded(limit,1,100)
    raw = await request(f"/guilds/{guild_id}/channels")
    active = await request(f"/guilds/{guild_id}/threads/active")
    items = {ch["id"]:channel_view({**ch,"guild_id":guild_id}) for ch in [*raw,*active.get("threads",[])]
             if ch.get("type") in CHANNEL_TYPES}
    ordered = sorted(items.values(),key=lambda x:(x.get("position",0),int(x["id"])))
    return {"items":ordered[offset:offset+limit],"total":len(ordered),
            "next_offset":offset+limit if offset+limit<len(ordered) else None,
            "note":"Архивные ветки запрашиваются отдельно через list_archived_threads."}


async def list_archived_threads(parent_id: str, kind: str = "public", before: str | None = None,
                                limit: int = 50) -> dict[str, Any]:
    ch = await channel(parent_id)
    bounded(limit,1,100)
    if kind not in {"public","joined_private"}:
        raise ValueError("kind: public или joined_private.")
    if kind == "joined_private" and before:
        snowflake(before)
    elif before:
        datetime.fromisoformat(before.replace("Z","+00:00"))
    suffix = "threads/archived/public" if kind=="public" else "users/@me/threads/archived/private"
    data = await request(f"/channels/{parent_id}/{suffix}",before=before,limit=limit)
    threads = data.get("threads",[])
    next_before = None
    if data.get("has_more") and threads:
        last = threads[-1]
        next_before = last["id"] if kind=="joined_private" else last.get("thread_metadata",{}).get("archive_timestamp")
    return {"items":[channel_view({**t,"guild_id":ch["guild_id"]}) for t in threads],
            "has_more":bool(data.get("has_more")),"next_before":next_before}


async def channel_info(channel_id: str) -> dict[str, Any]:
    ch = await channel(channel_id)
    info = channel_view(ch)
    if info["readable"]:
        path = f"/channels/{channel_id}/messages"
        first = await request(path,after="0",limit=1)
        last = await request(path,limit=1)
        def brief(rows):
            if not rows:return None
            m = message_view(rows[0],ch["guild_id"])
            return {k:m[k] for k in ("id","timestamp","url") if k in m}
        info.update(first_message=brief(first),last_message=brief(last),
                    history_note="Пустой ответ может означать отсутствие сообщений или прав READ_MESSAGE_HISTORY.")
    return info


async def read_history(channel_id: str, after_date: str | None = None, before_date: str | None = None,
                       after_id: str | None = None, limit: int = 20) -> dict[str, Any]:
    ch = await channel(channel_id,readable=True)
    bounded(limit,1,50)
    start = max(0,date_id(after_date)-1) if after_date else 0
    end = date_id(before_date) if before_date else None
    if after_id:
        start = max(start,int(snowflake(after_id)))
    if end is not None and start >= end:
        return {"items":[],"next_after_id":None,"has_more":False}
    batch = await request(f"/channels/{channel_id}/messages",after=str(start),limit=limit)
    batch = sorted(batch,key=lambda x:int(x["id"]))
    selected = [m for m in batch if int(m["id"])>start and (end is None or int(m["id"])<end)]
    more = bool(selected and len(batch)==limit and len(selected)==len(batch))
    return {"items":[message_view(m,ch["guild_id"]) for m in selected],
            "has_more":more,"next_after_id":selected[-1]["id"] if more else None}


async def search_messages(guild_id: str, query: str | None = None, channel_ids: list[str] | None = None,
                          author_ids: list[str] | None = None, mentions: list[str] | None = None,
                          after_date: str | None = None, before_date: str | None = None,
                          has: list[str] | None = None, pinned: bool | None = None,
                          sort_by: str = "relevance", sort_order: str = "desc",
                          offset: int = 0, limit: int = 25) -> dict[str, Any]:
    guild_id = allowed_guild(guild_id)
    bounded(offset,0,9975); bounded(limit,1,25)
    if query is not None and len(query)>1024:
        raise ValueError("Поисковый запрос не длиннее 1024 символов.")
    for ids,cap in ((channel_ids,50),(author_ids,100),(mentions,100)):
        if ids and len(ids)>cap: raise ValueError(f"Максимум {cap} ID.")
        for i in ids or []:snowflake(i)
    for cid in channel_ids or []:
        if (await channel(cid))["guild_id"] != guild_id:
            raise PermissionError("Канал находится на другом сервере.")
    if sort_by not in ("relevance","timestamp") or sort_order not in ("asc","desc"):
        raise ValueError("Недопустимый способ сортировки.")
    if has and (len(has)>16 or any(h.lstrip("-") not in {"image","sound","video","file","sticker","embed","link","poll","snapshot"} for h in has)):
        raise ValueError("Недопустимый фильтр has.")
    min_id = max(0,date_id(after_date)-1) if after_date else None
    max_id = date_id(before_date) if before_date else None
    if min_id is not None and max_id is not None and min_id>=max_id:
        return {"status":"ok","items":[],"total_results":0,"next_offset":None}
    result = await request(f"/guilds/{guild_id}/messages/search",
        content=query or None,channel_id=channel_ids,author_id=author_ids,mentions=mentions,
        min_id=str(min_id) if min_id is not None else None,max_id=str(max_id) if max_id is not None else None,
        has=has,pinned=str(pinned).lower() if pinned is not None else None,sort_by=sort_by,sort_order=sort_order,
        offset=offset,limit=limit)
    if result.get("code")==110000 or ("messages" not in result and "retry_after" in result):
        return {"status":"index_pending","items":[],"retry_after":result.get("retry_after",2),
                "documents_indexed":result.get("documents_indexed")}
    if "messages" not in result:
        raise RuntimeError("Discord вернул неожиданный ответ на поиск.")
    seen=set(); matches=[]
    for group in result["messages"]:
        for msg in group:
            key=msg["id"]
            if key not in seen and (not channel_ids or msg.get("channel_id") in channel_ids):
                seen.add(key);matches.append(message_view(msg,guild_id))
    total=result.get("total_results")
    next_offset=offset+limit if (total is None or offset+limit<total) and offset+limit<=9975 else None
    return {"status":"ok","items":matches,"total_results":total,"next_offset":next_offset,
            "deep_indexing":bool(result.get("doing_deep_historical_index")),
            "offset_limit_reached":next_offset is None and (total or 0)>offset+limit}


async def get_message(channel_id: str | None = None, message_id: str | None = None,
                      link: str | None = None) -> dict[str, Any]:
    linked_guild=None
    if link:
        match=re.fullmatch(r"https://(?:www\.)?discord(?:app)?\.com/channels/([0-9]+)/([0-9]+)/([0-9]+)/?",link)
        if not match: raise ValueError("Ожидается ссылка Discord на сообщение сервера.")
        linked_guild,channel_id,message_id=match.groups()
        allowed_guild(linked_guild)
    if not channel_id or not message_id:
        raise ValueError("Укажите link либо channel_id и message_id.")
    ch=await channel(channel_id,readable=True)
    if linked_guild and linked_guild!=ch["guild_id"]:
        raise PermissionError("Ссылка не соответствует серверу.")
    m=await request(f"/channels/{channel_id}/messages/{snowflake(message_id)}")
    return message_view(m,ch["guild_id"])


async def message_context(channel_id: str, message_id: str, limit: int = 21) -> dict[str, Any]:
    ch=await channel(channel_id,readable=True)
    bounded(limit,1,50)
    rows=await request(f"/channels/{channel_id}/messages",around=snowflake(message_id),limit=limit)
    return {"items":[message_view(m,ch["guild_id"]) for m in sorted(rows,key=lambda x:int(x["id"]))],
            "anchor_id":message_id,"anchor_found":any(m["id"]==message_id for m in rows)}


async def pinned_messages(channel_id: str, before: str | None = None, limit: int = 20) -> dict[str, Any]:
    ch=await channel(channel_id,readable=True)
    bounded(limit,1,50)
    if before:datetime.fromisoformat(before.replace("Z","+00:00"))
    result=await request(f"/channels/{channel_id}/messages/pins",before=before,limit=limit)
    rows=result.get("items",[])
    more=bool(result.get("has_more"))
    return {"items":[{"pinned_at":p["pinned_at"],"message":message_view(p["message"],ch["guild_id"])} for p in rows],
            "has_more":more,"next_before":rows[-1]["pinned_at"] if more and rows else None}
