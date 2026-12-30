"""Bounded tools for event-first Discord research. All writes are local drafts."""
from __future__ import annotations

import json
import time
import uuid
from datetime import datetime, timezone
from typing import Any

import discord_reader as reader
import chronology_db
from research_db import db, session, source, store_message, touch

STAGES={"discovery","collection","analysis","review","paused","finished_draft"}
KINDS={"boundary","event","participant","relationship","consequence","contradiction","question","note"}
CERTAINTY={"explicit","inferred","uncertain","contradicted"}
RELATIONS={"before","parallel","continuation","causes","related","contradicts"}

def checked_text(value,cap,label,required=False):
    if not isinstance(value,str) or len(value)>cap or (required and not value.strip()):
        raise ValueError(f"{label}: максимум {cap} символов, проверьте заполнение.")
    return value.strip()

def utc(value):
    dt=datetime.fromisoformat(value.replace("Z","+00:00"))
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)

def paging(offset,limit,total):
    return offset+limit if offset+limit<total else None

def research_create(guild_id:str,title:str,question:str,unit_id:str|None=None)->dict[str,Any]:
    guild_id=reader.allowed_guild(guild_id)
    title=checked_text(title,200,"Название",True);question=checked_text(question,4000,"Цель",True)
    if unit_id is not None and unit_id not in {u[0] for u in chronology_db.UNITS}:
        raise ValueError("Неизвестная сюжетная единица.")
    sid=uuid.uuid4().hex;now=time.time()
    with db() as c:
        c.execute("INSERT INTO research_sessions(session_id,guild_id,title,question,unit_id,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                  (sid,guild_id,title,question,unit_id,now,now))
    return {"session_id":sid,"stage":"discovery","status":"draft"}

def research_list(guild_id:str,offset:int=0,limit:int=20)->dict[str,Any]:
    guild_id=reader.allowed_guild(guild_id);reader.bounded(offset,0,100000);reader.bounded(limit,1,50)
    with db() as c:
        total=c.execute("SELECT count(*) FROM research_sessions WHERE guild_id=?",(guild_id,)).fetchone()[0]
        rows=c.execute("SELECT * FROM research_sessions WHERE guild_id=? ORDER BY updated_at DESC,session_id LIMIT ? OFFSET ?",(guild_id,limit,offset)).fetchall()
    return {"items":[dict(r) for r in rows],"total":total,"next_offset":paging(offset,limit,total)}

def research_get(session_id:str,section:str="overview",offset:int=0,limit:int=20)->dict[str,Any]:
    reader.bounded(offset,0,100000);reader.bounded(limit,1,50)
    if section not in {"overview","sources","findings","relations"}:raise ValueError("section: overview, sources, findings, relations.")
    with db() as c:
        s=session(c,session_id)
        if section=="overview":
            s["message_count"]=c.execute("SELECT count(*) FROM research_messages WHERE session_id=?",(session_id,)).fetchone()[0]
            s["relation_count"]=c.execute("SELECT count(*) FROM research_relations WHERE session_id=?",(session_id,)).fetchone()[0]
            s["finding_count"]=c.execute("SELECT count(*) FROM research_findings WHERE session_id=?",(session_id,)).fetchone()[0]
            s["sources_by_status"]={r[0]:r[1] for r in c.execute("SELECT status,count(*) FROM research_sources WHERE session_id=? GROUP BY status",(session_id,))}
            s["status"]="draft"
            return s
        table,order={"sources":("research_sources","after_date,source_id"),"findings":("research_findings","created_at,finding_id"),"relations":("research_relations","created_at,relation_id")}[section]
        total=c.execute(f"SELECT count(*) FROM {table} WHERE session_id=?",(session_id,)).fetchone()[0]
        rows=c.execute(f"SELECT * FROM {table} WHERE session_id=? ORDER BY {order} LIMIT ? OFFSET ?",(session_id,limit,offset)).fetchall()
        items=[]
        for row in rows:
            item=dict(row)
            if section=="findings":
                item["participants"]=json.loads(item.pop("participants_json"))
            if section in {"findings","relations"}:
                item["evidence_urls"]=json.loads(item.pop("evidence_json"))
            items.append(item)
    return {"session_id":session_id,"items":items,"total":total,"next_offset":paging(offset,limit,total)}

async def research_add_source(session_id:str,channel_id:str,after_date:str,before_date:str,note:str="")->dict[str,Any]:
    a,b=utc(after_date),utc(before_date)
    if a>=b:raise ValueError("Начало должно предшествовать концу.")
    note=checked_text(note,2000,"Комментарий")
    with db() as c:s=session(c,session_id)
    ch=await reader.channel(channel_id,readable=True)
    if ch["guild_id"]!=s["guild_id"]:raise PermissionError("Источник не относится к серверу исследования.")
    with db() as c:
        session(c,session_id)
        c.execute("INSERT OR IGNORE INTO research_sources(source_id,session_id,channel_id,channel_name,after_date,before_date,note) VALUES(?,?,?,?,?,?,?)",
                  (uuid.uuid4().hex,session_id,channel_id,ch.get("name",""),a.isoformat(),b.isoformat(),note))
        row=c.execute("SELECT * FROM research_sources WHERE session_id=? AND channel_id=? AND after_date=? AND before_date=?",(session_id,channel_id,a.isoformat(),b.isoformat())).fetchone()
        touch(c,session_id)
    return dict(row)

async def research_collect(session_id:str,source_id:str,max_pages:int=2,page_size:int=50)->dict[str,Any]:
    reader.bounded(max_pages,1,4);reader.bounded(page_size,1,50)
    fetched=inserted=0
    for _ in range(max_pages):
        with db() as c:
            s=session(c,session_id);src=source(c,session_id,source_id)
        if src["status"]=="complete":break
        page=await reader.read_history(src["channel_id"],src["after_date"],src["before_date"],src["cursor_id"],page_size)
        items=page["items"];more=page["has_more"]
        a,b=utc(src["after_date"]),utc(src["before_date"])
        last=src["cursor_id"]
        # Validate before advancing; a malformed or stalled upstream page cannot checkpoint past evidence.
        for m in items:
            mid=reader.snowflake(m["id"])
            if m["channel_id"]!=src["channel_id"] or m["guild_id"]!=s["guild_id"]:
                raise PermissionError("Сообщение не принадлежит источнику.")
            if not (a<=utc(m["timestamp"])<b) or (last and int(mid)<=int(last)):
                raise RuntimeError("Некорректный диапазон или порядок страницы Discord.")
            last=mid
        if more and (not items or page["next_after_id"]!=last):
            raise RuntimeError("Discord не продвинул курсор; повторите позже.")
        with db() as c:
            current=source(c,session_id,source_id)
            if current["cursor_id"]!=src["cursor_id"] or current["status"]!=src["status"]:
                # Another collector won the race. Read its checkpoint on the next iteration.
                continue
            for m in items:inserted+=store_message(c,session_id,s["guild_id"],m)
            fetched+=len(items)
            c.execute("UPDATE research_sources SET cursor_id=?,status=?,fetched=fetched+? WHERE source_id=?",
                      (last,"partial" if more else "complete",len(items),source_id))
            touch(c,session_id)
        if not more:break
    with db() as c:state=source(c,session_id,source_id)
    return {"source_id":source_id,"fetched":fetched,"inserted":inserted,"status":state["status"],"next_after_id":state["cursor_id"]}

async def research_add_anchors(session_id:str,message_urls:list[str])->dict[str,Any]:
    if not 1<=len(message_urls)<=10:raise ValueError("От 1 до 10 ссылок.")
    with db() as c:s=session(c,session_id)
    inserted=0;items=[];errors=[]
    for url in dict.fromkeys(u.split("?",1)[0].split("#",1)[0] for u in message_urls):
        try:
            # Refuse another guild before retrieving message text.
            if not url.startswith(f"https://discord.com/channels/{s['guild_id']}/"):
                raise PermissionError("Ссылка другого сервера.")
            m=await reader.get_message(link=url)
            with db() as c:
                session(c,session_id)
                inserted+=store_message(c,session_id,s["guild_id"],m)
                touch(c,session_id)
            items.append({"id":m["id"],"url":m["url"],"timestamp":m["timestamp"]})
        except (ValueError,PermissionError,RuntimeError) as exc:
            errors.append({"url":url,"error":str(exc)})
    return {"inserted":inserted,"items":items,"errors":errors}

def research_messages(session_id:str,after_message_id:str|None=None,limit:int=15)->dict[str,Any]:
    reader.bounded(limit,1,30)
    key=reader.snowflake(after_message_id).zfill(20) if after_message_id else ""
    with db() as c:
        session(c,session_id)
        rows=c.execute("SELECT message_id,snapshot_json FROM research_messages WHERE session_id=? AND sort_key>? ORDER BY sort_key LIMIT ?",
                       (session_id,key,limit+1)).fetchall()
        incomplete=c.execute("SELECT count(*) FROM research_sources WHERE session_id=? AND status!='complete'",(session_id,)).fetchone()[0]
    more=len(rows)>limit;rows=rows[:limit]
    return {"items":[json.loads(r["snapshot_json"]) for r in rows],"has_more":more,
            "next_after_id":rows[-1]["message_id"] if more else None,"incomplete_sources":incomplete,
            "note":"Порядок публикаций UTC, не игровое время. При добавлении более ранних источников начните просмотр заново. Полнота только для выбранных видимых диапазонов."}

def research_save_finding(session_id:str,kind:str,summary:str,evidence_message_ids:list[str],world_date:str|None=None,
                          participants:list[str]|None=None,certainty:str="uncertain",note:str="")->dict[str,Any]:
    if kind not in KINDS or certainty not in CERTAINTY:raise ValueError("Недопустимый вид находки или уровень уверенности.")
    summary=checked_text(summary,8000,"Вывод",True);note=checked_text(note,4000,"Примечание")
    if world_date is not None:world_date=checked_text(world_date,128,"Игровая дата",True)
    if not 1<=len(evidence_message_ids)<=30:raise ValueError("Нужно от 1 до 30 сохранённых сообщений.")
    ids=list(dict.fromkeys(reader.snowflake(i) for i in evidence_message_ids))
    if len(participants or [])>50:raise ValueError("Максимум 50 участников.")
    names=list(dict.fromkeys(checked_text(p,200,"Участник",True) for p in (participants or [])))
    fid=uuid.uuid4().hex
    with db() as c:
        session(c,session_id);urls=[]
        for mid in ids:
            row=c.execute("SELECT snapshot_json FROM research_messages WHERE session_id=? AND message_id=?",(session_id,mid)).fetchone()
            if not row:raise ValueError("Доказательство не сохранено в этом исследовании.")
            urls.append(json.loads(row["snapshot_json"])["url"])
        c.execute("INSERT INTO research_findings(finding_id,session_id,kind,summary,world_date,participants_json,certainty,note,evidence_json,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                  (fid,session_id,kind,summary,world_date,json.dumps(names,ensure_ascii=False),certainty,note,json.dumps(urls),time.time()))
        touch(c,session_id)
    return {"finding_id":fid,"status":"draft","evidence_urls":urls}

def research_checkpoint(session_id:str,stage:str,checkpoint:str,next_action:str="",last_analyzed_message_id:str|None=None)->dict[str,Any]:
    if stage not in STAGES:raise ValueError("Неизвестный этап исследования.")
    checkpoint=checked_text(checkpoint,12000,"Состояние",True);next_action=checked_text(next_action,4000,"Следующий шаг")
    with db() as c:
        previous=session(c,session_id)
        mid=last_analyzed_message_id
        if mid is not None:
            reader.snowflake(mid)
            if not c.execute("SELECT 1 FROM research_messages WHERE session_id=? AND message_id=?",(session_id,mid)).fetchone():
                raise ValueError("Курсор анализа не принадлежит исследованию.")
        else:mid=previous["last_analyzed_message_id"]
        c.execute("UPDATE research_sessions SET stage=?,checkpoint=?,next_action=?,last_analyzed_message_id=?,updated_at=? WHERE session_id=?",
                  (stage,checkpoint,next_action,mid,time.time(),session_id))
    return {"session_id":session_id,"stage":stage,"status":"draft"}

def research_link_findings(session_id:str,from_finding_id:str,to_finding_id:str,relation:str,
                           evidence_message_ids:list[str],certainty:str="uncertain",note:str="")->dict[str,Any]:
    if relation not in RELATIONS or certainty not in CERTAINTY or from_finding_id==to_finding_id:
        raise ValueError("Недопустимая связь, уверенность или петля.")
    note=checked_text(note,4000,"Примечание")
    if not 1<=len(evidence_message_ids)<=30:raise ValueError("Нужно от 1 до 30 сохранённых сообщений.")
    ids=list(dict.fromkeys(reader.snowflake(i) for i in evidence_message_ids))
    rid=uuid.uuid4().hex
    with db() as c:
        session(c,session_id)
        for fid in (from_finding_id,to_finding_id):
            if not c.execute("SELECT 1 FROM research_findings WHERE session_id=? AND finding_id=?",(session_id,fid)).fetchone():
                raise ValueError("Находка не принадлежит исследованию.")
        urls=[]
        for mid in ids:
            row=c.execute("SELECT snapshot_json FROM research_messages WHERE session_id=? AND message_id=?",(session_id,mid)).fetchone()
            if not row:raise ValueError("Доказательство не сохранено в этом исследовании.")
            urls.append(json.loads(row["snapshot_json"])["url"])
        c.execute("INSERT INTO research_relations(relation_id,session_id,from_finding_id,to_finding_id,relation,certainty,note,evidence_json,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                  (rid,session_id,from_finding_id,to_finding_id,relation,certainty,note,json.dumps(urls),time.time()))
        touch(c,session_id)
    return {"relation_id":rid,"status":"draft","evidence_urls":urls}
