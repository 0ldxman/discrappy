"""Bounded interval discovery; only message endpoints are fetched, not histories."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any

import discord_reader as reader
import discord_rest as rest
import chronology_db as store


def utc(value:str)->datetime:
    try:dt=datetime.fromisoformat(value.replace("Z","+00:00"))
    except (ValueError,AttributeError):raise ValueError("Используйте ISO 8601, например 2019-12-01.") from None
    if dt.tzinfo is None:dt=dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def creation_time(snowflake:str)->str:
    return datetime.fromtimestamp(((int(snowflake)>>22)+rest.DISCORD_EPOCH)/1000,tz=timezone.utc).isoformat()


def descriptor(ch:dict,guild_id:str,start:str,end:str)->dict[str,Any]:
    return {"guild_id":guild_id,"channel_id":ch["id"],"channel_name":ch.get("name"),
            "parent_id":ch.get("parent_id"),"type":ch.get("type"),
            "channel_created_at":creation_time(ch["id"]),"requested_start":start,"requested_end":end}


async def probe(guild_id:str,ch:dict,start:datetime,end:datetime,refresh:bool)->dict[str,Any]:
    cid=reader.snowflake(ch["id"])
    s,e=start.isoformat(),end.isoformat()
    item=descriptor(ch,guild_id,s,e)
    if not refresh:
        cached=store.cache_get(guild_id,cid,s,e)
        if cached:return cached
    if ch.get("type") not in rest.TEXT_CHANNEL_TYPES:
        return {**item,"status":"not_message_channel"}
    if utc(item["channel_created_at"])>=end:
        return store.cache_store(guild_id,cid,s,e,{**item,"status":"created_after_period"})
    path=f"/channels/{cid}/messages"
    # Discord permits only one of after/before/around. Query the nearest message
    # at each boundary and check both against the requested half-open interval.
    after_id=str(max(0,reader.date_id(s)-1))
    before_id=str(reader.date_id(e))
    first=await reader.request(path,after=after_id,limit=1)
    if not first or not start<=utc(first[0]["timestamp"])<end:
        return store.cache_store(guild_id,cid,s,e,{**item,"status":"no_visible_messages_in_period"})
    last=await reader.request(path,before=before_id,limit=1)
    if (not last or not start<=utc(last[0]["timestamp"])<end
            or int(last[0]["id"])<int(first[0]["id"])):
        return {**item,"status":"inconsistent_endpoints","reason":"Границы изменились или нет прав; повторите с refresh=true."}
    f,l=first[0],last[0]
    for m in (f,l):
        reader.snowflake(m["id"])
        if m.get("channel_id")!=cid:raise RuntimeError("Discord returned a different channel.")
    base=f"https://discord.com/channels/{guild_id}/{cid}/"
    item.update(status="active_in_period",first_message_id=f["id"],last_message_id=l["id"],
                first_message_at=utc(f["timestamp"]).isoformat(),last_message_at=utc(l["timestamp"]).isoformat(),
                first_message_url=base+f["id"],last_message_url=base+l["id"])
    return store.cache_store(guild_id,cid,s,e,item)


async def find_sources(guild_id:str,after_date:str,before_date:str,
                       channel_ids:list[str]|None=None,parent_id:str|None=None,
                       archived_parent_id:str|None=None,archive_kind:str="public",
                       archive_before:str|None=None,offset:int=0,limit:int=10,
                       refresh:bool=False)->dict[str,Any]:
    """Find channels with visible activity in [after_date,before_date); cache metadata only.

    Use channel_ids for a known set, parent_id for a category/parent subtree,
    or archived_parent_id to page one parent's archived threads. With no
    selection, scan ordinary channels and active threads across the guild.
    """
    guild_id=reader.allowed_guild(guild_id)
    start,end=utc(after_date),utc(before_date)
    if start>=end:raise ValueError("Дата начала должна быть раньше даты окончания.")
    reader.bounded(offset,0,100000);reader.bounded(limit,1,12)
    if sum(x is not None for x in (channel_ids,parent_id,archived_parent_id))>1:
        raise ValueError("Выберите только один режим: channel_ids, parent_id или archived_parent_id.")
    if archive_before and not archived_parent_id:raise ValueError("archive_before используется вместе с archived_parent_id.")
    errors=[]; total=None; next_offset=None; next_archive=None; archive_more=False
    if archived_parent_id:
        if offset:raise ValueError("У архивных веток курсор archive_before, не offset.")
        p=await reader.channel(archived_parent_id)
        if p.get("guild_id")!=guild_id:raise PermissionError("Родитель вне выбранного сервера.")
        page=await reader.list_archived_threads(archived_parent_id,kind=archive_kind,before=archive_before,limit=limit)
        chosen=page["items"]; next_archive=page.get("next_before");archive_more=page.get("has_more",False)
    elif channel_ids is not None:
        if len(channel_ids)>1000:raise ValueError("Максимум 1000 ID; обработка по страницам.")
        ids=list(dict.fromkeys(reader.snowflake(x) for x in channel_ids))
        total=len(ids);next_offset=offset+limit if offset+limit<total else None
        chosen=[{"id":cid,"lookup":True} for cid in ids[offset:offset+limit]]
    else:
        raw=await reader.request(f"/guilds/{guild_id}/channels")
        active=await reader.request(f"/guilds/{guild_id}/threads/active")
        all_channels={str(ch["id"]):ch for ch in [*raw,*active.get("threads",[])]}
        def under(ch):
            if parent_id is None:return True
            seen=set()
            while ch:
                cid=ch.get("id")
                if cid==parent_id:return True
                if cid in seen:break
                seen.add(cid);ch=all_channels.get(ch.get("parent_id"))
            return False
        if parent_id:
            reader.snowflake(parent_id)
            if parent_id not in all_channels:raise ValueError("Родитель отсутствует в списке каналов сервера.")
        candidates=sorted((ch for ch in all_channels.values() if ch.get("type") in rest.TEXT_CHANNEL_TYPES and under(ch)),
                          key=lambda ch:int(ch["id"]))
        total=len(candidates);next_offset=offset+limit if offset+limit<total else None
        chosen=candidates[offset:offset+limit]
    sem=asyncio.Semaphore(2)
    async def work(ch):
        async with sem:
            try:
                if ch.get("lookup"):
                    ch=await reader.channel(ch["id"])
                    if ch.get("guild_id")!=guild_id:raise PermissionError("Канал вне выбранного сервера.")
                return await probe(guild_id,ch,start,end,refresh)
            except Exception as exc:
                # The ID is already selected/validated; never return secrets or raw message bodies.
                return {"channel_id":ch["id"],"status":"error","error":str(exc)[:240]}
    rows=await asyncio.gather(*(work(ch) for ch in chosen))
    matches=[r for r in rows if r["status"]=="active_in_period"]
    errors=[r for r in rows if r["status"] in ("error","inconsistent_endpoints")]
    nonmatching=[r for r in rows if r["status"] not in ("active_in_period","error","inconsistent_endpoints")]
    return {"guild_id":guild_id,"requested_start":start.isoformat(),"requested_end":end.isoformat(),
            "checked":len(chosen),"matches":matches,"nonmatching":nonmatching,"errors":errors,
            "candidate_total":total,"next_offset":next_offset,"next_archive_before":next_archive,
            "archive_has_more":archive_more,
            "note":"Период подтверждает лишь видимую активность, не принадлежность к акту. Отсутствие видимых сообщений может означать недостаточные права. Архивные ветки проверяются отдельно."}
