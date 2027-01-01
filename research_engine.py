"""Resumable archive collection, derived FTS and explicit source coverage.
All work is local except existing authenticated read-only Discord collection.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from contextlib import contextmanager, asynccontextmanager
from typing import Any

import discord_reader as reader
import research_tools as research
from research_db import db, session, source
from research_batch import _compact, pack_rows, _json_size

LOG = logging.getLogger(__name__)
SCHEMA = (
    """CREATE TABLE IF NOT EXISTS research_queue(
        source_id TEXT PRIMARY KEY REFERENCES research_sources(source_id),
        session_id TEXT NOT NULL REFERENCES research_sessions(session_id),
        state TEXT NOT NULL DEFAULT 'queued', paused INTEGER NOT NULL DEFAULT 0,
        attempts INTEGER NOT NULL DEFAULT 0, due REAL NOT NULL DEFAULT 0,
        lease_until REAL NOT NULL DEFAULT 0, lease_token TEXT, error TEXT NOT NULL DEFAULT '',
        updated_at REAL NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS research_queue_ready ON research_queue(state,paused,due,lease_until)",
    """CREATE VIRTUAL TABLE IF NOT EXISTS research_archive_fts USING fts5(
        body, people, embeds, attachments, tokenize='unicode61')""",
    """CREATE TABLE IF NOT EXISTS research_index_progress(
        guild_id TEXT PRIMARY KEY, last_rowid INTEGER NOT NULL DEFAULT 0)""",
    """CREATE TABLE IF NOT EXISTS research_coverage_ranges(
        range_id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES research_sessions(session_id),
        source_id TEXT NOT NULL REFERENCES research_sources(source_id),
        first_key TEXT NOT NULL,last_key TEXT NOT NULL,level INTEGER NOT NULL,
        note TEXT NOT NULL,created_at REAL NOT NULL,
        UNIQUE(source_id,first_key,last_key,level,note))""",
    "CREATE INDEX IF NOT EXISTS research_coverage_source ON research_coverage_ranges(source_id,first_key,last_key,level)",
    "CREATE INDEX IF NOT EXISTS research_messages_channel_order ON research_messages(session_id,channel_id,sort_key)",
)

@contextmanager
def engine_db():
    with db() as c:
        for stmt in SCHEMA:c.execute(stmt)
        yield c

def research_enqueue(session_id:str,source_ids:list[str]|None=None)->dict[str,Any]:
    """Arm selected existing source windows; no auto-expansion of access."""
    if source_ids is not None and (not 1<=len(source_ids)<=200):
        raise ValueError("Укажите 1–200 существующих источников либо оставьте source_ids пустым.")
    with engine_db() as c:
        session(c,session_id)
        if source_ids is None:
            rows=c.execute("SELECT source_id,status FROM research_sources WHERE session_id=?",(session_id,)).fetchall()
        else:
            rows=[source(c,session_id,sid) for sid in dict.fromkeys(source_ids)]
        added=0
        for row in rows:
            if row["status"]=="complete":continue
            added+=c.execute("INSERT OR IGNORE INTO research_queue(source_id,session_id,updated_at) VALUES(?,?,?)",
                             (row["source_id"],session_id,time.time())).rowcount
    return {"session_id":session_id,"queued_new":added,"note":"Сбор работает в фоне, даже если чат закрыт. Пауза/ошибки прежних заданий не сбрасываются."}

def research_queue_status(session_id:str,offset:int=0,limit:int=100)->dict[str,Any]:
    reader.bounded(offset,0,100000);reader.bounded(limit,1,100)
    with engine_db() as c:
        session(c,session_id)
        rows=c.execute("""SELECT q.*,s.channel_name,s.channel_id,s.status AS source_status,s.fetched,s.cursor_id
            FROM research_queue q JOIN research_sources s USING(source_id)
            WHERE q.session_id=? ORDER BY q.updated_at, q.source_id LIMIT ? OFFSET ?""",(session_id,limit,offset)).fetchall()
        total=c.execute("SELECT count(*) FROM research_queue WHERE session_id=?",(session_id,)).fetchone()[0]
        counts={r[0]:r[1] for r in c.execute("""SELECT CASE WHEN s.status='complete' THEN 'complete' WHEN q.paused=1 THEN 'paused' ELSE q.state END AS effective,count(*)
            FROM research_queue q JOIN research_sources s USING(source_id) WHERE q.session_id=? GROUP BY effective""",(session_id,))}
        source_counts={r[0]:r[1] for r in c.execute("SELECT status,count(*) FROM research_sources WHERE session_id=? GROUP BY status",(session_id,))}
    items=[]
    for row in rows:
        item=dict(row);item["status"]="complete" if item["source_status"]=="complete" else "paused" if item["paused"] else item["state"]
        item.pop("lease_token",None);items.append(item)
    return {"session_id":session_id,"items":items,"total":total,"queue_states":counts,"source_states":source_counts,
            "next_offset":offset+limit if offset+limit<total else None}

def research_queue_control(session_id:str,action:str,source_id:str|None=None)->dict[str,Any]:
    if action not in {"pause","resume","retry_failed"}:raise ValueError("action: pause, resume, retry_failed")
    with engine_db() as c:
        session(c,session_id)
        if source_id is not None:source(c,session_id,source_id)
        where="session_id=?"+(" AND source_id=?" if source_id else "")
        args=(session_id,source_id) if source_id else (session_id,)
        if action=="pause":
            n=c.execute(f"UPDATE research_queue SET paused=1 WHERE {where} AND state!='complete'",args).rowcount
        elif action=="resume":
            n=c.execute(f"UPDATE research_queue SET paused=0 WHERE {where}",args).rowcount
        else:
            n=c.execute(f"UPDATE research_queue SET state='queued',paused=0,attempts=0,due=0,error='',lease_until=0,lease_token=NULL WHERE {where} AND state='failed'",args).rowcount
    return {"session_id":session_id,"action":action,"affected":n}

async def worker_once(collector=None)->bool:
    """Claim one bounded step; expired leases resume, never skip saved cursors."""
    collector=collector or research.research_collect
    now=time.time();token=uuid.uuid4().hex
    allowed=reader.configured_guilds()
    if not allowed:return False
    placeholders=",".join("?" for _ in allowed)
    with engine_db() as c:
        c.execute("""UPDATE research_queue SET state='complete',lease_token=NULL,lease_until=0
                  WHERE state!='complete' AND source_id IN (SELECT source_id FROM research_sources WHERE status='complete')""")
        row=c.execute(f"""SELECT q.* FROM research_queue q JOIN research_sessions s USING(session_id)
            WHERE s.guild_id IN ({placeholders}) AND q.paused=0 AND
            ((q.state='queued' AND q.due<=?) OR (q.state='running' AND q.lease_until<=?))
            ORDER BY q.updated_at,q.source_id LIMIT 1""",(*allowed,now,now)).fetchone()
        if not row:return False
        j=dict(row)
        c.execute("UPDATE research_queue SET state='running',lease_token=?,lease_until=?,updated_at=? WHERE source_id=?",
                  (token,now+180,now,j["source_id"]))
    state="queued";attempts=0;due=0;error=""
    try:
        result=await asyncio.wait_for(collector(j["session_id"],j["source_id"],max_pages=4,page_size=50),timeout=120)
        if result["status"]=="complete":state="complete"
        elif not result.get("fetched",0):due=time.time()+2
    except asyncio.CancelledError:
        with engine_db() as c:
            c.execute("UPDATE research_queue SET state='queued',lease_token=NULL,lease_until=0,updated_at=? WHERE source_id=? AND lease_token=?",
                      (time.time(),j["source_id"],token))
        raise
    except Exception as exc:
        attempts=j["attempts"]+1
        # Do not expose HTTP bodies, tokens, or arbitrary exception messages.
        error=type(exc).__name__
        state="failed" if isinstance(exc,(ValueError,PermissionError)) or attempts>=5 else "queued"
        due=time.time()+min(300,2**attempts*5)
    with engine_db() as c:
        c.execute("""UPDATE research_queue SET state=?,attempts=?,due=?,error=?,lease_token=NULL,lease_until=0,updated_at=?
                    WHERE source_id=? AND lease_token=?""",(state,attempts,due,error,time.time(),j["source_id"],token))
    return True

def _index_cursor(c,guild_id):
    r=c.execute("SELECT last_rowid FROM research_index_progress WHERE guild_id=?",(guild_id,)).fetchone()
    return r[0] if r else 0

def _index_state(c,guild_id):
    cursor=_index_cursor(c,guild_id)
    total,remaining=c.execute("""SELECT count(*),coalesce(sum(r.rowid>?),0) FROM research_messages r
        JOIN research_sessions s USING(session_id) WHERE s.guild_id=?""",(cursor,guild_id)).fetchone()
    return {"guild_id":guild_id,"indexed":total-remaining,"remaining":remaining,"total":total,"complete":remaining==0,
            "note":"Счётчики снимков по досье; поиск по серверу устраняет повторные ID."}

def archive_index_status(guild_id:str)->dict[str,Any]:
    guild_id=reader.allowed_guild(guild_id)
    with engine_db() as c:return _index_state(c,guild_id)

def _texts(value):
    if isinstance(value,str):return value
    if isinstance(value,list):return " ".join(_texts(v) for v in value)
    if isinstance(value,dict):return " ".join(_texts(v) for k,v in value.items() if k not in {"url","proxy_url","icon_url","proxy_icon_url"})
    return ""

def archive_index_step(guild_id:str,limit:int=500)->dict[str,Any]:
    guild_id=reader.allowed_guild(guild_id);reader.bounded(limit,1,1000)
    with engine_db() as c:
        rows=c.execute("""SELECT r.rowid,r.snapshot_json FROM research_messages r JOIN research_sessions s USING(session_id)
          WHERE s.guild_id=? AND r.rowid>? ORDER BY r.rowid LIMIT ?""",(guild_id,_index_cursor(c,guild_id),limit)).fetchall()
        for row in rows:
            m=json.loads(row["snapshot_json"])
            c.execute("INSERT OR REPLACE INTO research_archive_fts(rowid,body,people,embeds,attachments) VALUES(?,?,?,?,?)",
                (row["rowid"],m.get("content",""),_texts([m.get("author"),m.get("mentions"),m.get("interaction_author")]),
                 _texts(m.get("embeds",[])),_texts(m.get("attachments",[]))))
        if rows:
            c.execute("""INSERT INTO research_index_progress VALUES(?,?) ON CONFLICT(guild_id) DO UPDATE SET last_rowid=excluded.last_rowid""",
                      (guild_id,rows[-1]["rowid"]))
        return {**_index_state(c,guild_id),"indexed_now":len(rows)}

def archive_search(guild_id:str,query:str|None=None,session_id:str|None=None,
                   channel_id:str|None=None,author_id:str|None=None,mention_id:str|None=None,
                   after_date:str|None=None,before_date:str|None=None,has_attachments:bool|None=None,
                   reply_to_id:str|None=None,offset:int=0,limit:int=25)->dict[str,Any]:
    """Search saved messages; literal words ANDed, no external search engine."""
    guild_id=reader.allowed_guild(guild_id);reader.bounded(offset,0,100000);reader.bounded(limit,1,50)
    cond=["s.guild_id=?"];args=[guild_id]
    if query is not None and query.strip():
        if len(query)>250:raise ValueError("query максимум 250 символов.")
        words=re.findall(r"[^\W_]+",query,flags=re.UNICODE)
        if not words:raise ValueError("Нужны слова поискового запроса.")
        cond.append("research_archive_fts MATCH ?");args.append(" AND ".join('"'+w+'"' for w in words))
    if session_id:cond.append("r.session_id=?");args.append(session_id)
    for value,clause in [(channel_id,"r.channel_id=?"),(author_id,"json_extract(r.snapshot_json,'$.author.id')=?"),
                         (reply_to_id,"json_extract(r.snapshot_json,'$.message_reference.message_id')=?")]:
        if value is not None:cond.append(clause);args.append(reader.snowflake(value))
    if mention_id is not None:
        cond.append("EXISTS(SELECT 1 FROM json_each(r.snapshot_json,'$.mentions') m WHERE json_extract(m.value,'$.id')=?)")
        args.append(reader.snowflake(mention_id))
    if after_date and before_date and research.utc(after_date)>=research.utc(before_date):raise ValueError("Некорректный диапазон.")
    if after_date:cond.append("r.sort_key>=?");args.append(str(reader.date_id(research.utc(after_date).isoformat())).zfill(20))
    if before_date:cond.append("r.sort_key<?");args.append(str(reader.date_id(research.utc(before_date).isoformat())).zfill(20))
    if has_attachments is not None:cond.append("coalesce(json_array_length(r.snapshot_json,'$.attachments'),0)"+(">0" if has_attachments else "=0"))
    with engine_db() as c:
        if session_id and session(c,session_id)["guild_id"]!=guild_id:raise PermissionError("Досье другого сервера.")
        status=_index_state(c,guild_id)
        rows=c.execute("""WITH matched AS (SELECT r.*,row_number() OVER(PARTITION BY r.message_id ORDER BY r.rowid DESC) AS duplicate_rank
            FROM research_archive_fts JOIN research_messages r ON r.rowid=research_archive_fts.rowid
            JOIN research_sessions s USING(session_id) WHERE """+" AND ".join(cond)+
            """) SELECT * FROM matched WHERE duplicate_rank=1 ORDER BY sort_key LIMIT ? OFFSET ?""",(*args,limit+1,offset)).fetchall()
    items=[]
    for row in rows[:limit]:
        m=json.loads(row["snapshot_json"])
        text=m.get("content","")
        # Show a bounded literal context around first match; exact text is available through details.
        if query:
            pos=text.casefold().find(words[0].casefold()) if 'words' in locals() else -1
            if pos>200:text="…"+text[max(0,pos-180):]
        items.append({"id":m["id"],"session_id":row["session_id"],"channel_id":m["channel_id"],"timestamp":m["timestamp"],
             "author":m.get("author",{}),"excerpt":text[:800],"url":m["url"],
              "mentions":m.get("mentions",[])[:5],
             "embed_excerpt":_texts(m.get("embeds",[]))[:500],
             "attachments":[a.get("filename") for a in m.get("attachments",[])][:20],"reply_to":(m.get("message_reference") or {}).get("message_id")})
    return {"items":items,"next_offset":offset+limit if len(rows)>limit else None,"index_status":status,
            "note":"Поиск только по собранным снимкам. Неполный индекс не доказывает отсутствия. Для падежей и псевдонимов ищите варианты."}

def archive_context(session_id:str,message_id:str,limit:int=15,max_chars:int=24000)->dict[str,Any]:
    reader.bounded(limit,1,21);reader.bounded(max_chars,4000,40000);mid=reader.snowflake(message_id)
    with engine_db() as c:
        s=session(c,session_id)
        target=c.execute("SELECT * FROM research_messages WHERE session_id=? AND message_id=?",(session_id,mid)).fetchone()
        if not target:raise ValueError("Сообщение не в досье.")
        q="SELECT snapshot_json FROM research_messages WHERE session_id=? AND channel_id=? AND sort_key"
        before=c.execute(q+"<? ORDER BY sort_key DESC LIMIT ?",(session_id,target["channel_id"],target["sort_key"],limit//2)).fetchall()
        after=c.execute(q+">? ORDER BY sort_key LIMIT ?",(session_id,target["channel_id"],target["sort_key"],limit-1-limit//2)).fetchall()
    # Keep target intact and trim only outer neighbors. Limit is a target, not a
    # promise to return all neighbors; exact omitted messages remain accessible.
    candidates=[*reversed(before),target,*after]
    center=len(before);left=center;right=center+1
    def response(a,b):
        people=[];items=[_compact(json.loads(r["snapshot_json"]),people) for r in candidates[a:b]]
        return {"guild_id":s["guild_id"],"items":items,"people":people,"target_id":mid,
                "omitted_neighbors":len(candidates)-(b-a),"over_budget":False,
                "note":"Локальные соседи в том же канале; если окно собрано частично, возможны пробелы. Ссылки по guild_id/channel_id/id."}
    result=response(left,right)
    if _json_size(result)>max_chars:
        result["over_budget"]=True;return result
    blocked=set()
    while (left>0 and "left" not in blocked) or (right<len(candidates) and "right" not in blocked):
        side="left" if left>0 and "left" not in blocked and (right>=len(candidates) or "right" in blocked or center-left<=right-center-1) else "right"
        a,b=(left-1,right) if side=="left" else (left,right+1)
        trial=response(a,b)
        if _json_size(trial)>max_chars:blocked.add(side)
        else:left,right,result=a,b,trial
    return result

def research_source_batch(session_id:str,source_id:str,after_message_id:str|None=None,
                          limit:int=200,max_chars:int=24000)->dict[str,Any]:
    reader.bounded(limit,1,200);reader.bounded(max_chars,4000,40000)
    with engine_db() as c:
        s=session(c,session_id);src=source(c,session_id,source_id);lo,hi=_bounds(src)
        key=reader.snowflake(after_message_id).zfill(20) if after_message_id else ""
        rows=c.execute("""SELECT message_id,snapshot_json FROM research_messages
            WHERE session_id=? AND channel_id=? AND sort_key>=? AND sort_key<? AND sort_key>?
            ORDER BY sort_key LIMIT ?""",(session_id,src["channel_id"],lo,hi,key,limit+1)).fetchall()
    result=pack_rows(s["guild_id"],rows,int(src["status"]!="complete"),limit,max_chars-256)
    result["source_id"]=source_id
    result["collection_status"]=src["status"]
    return result

LEVELS={"screened":1,"analyzed":2,"verified":3}

def _bounds(src):
    return (str(reader.date_id(src["after_date"])).zfill(20),str(reader.date_id(src["before_date"])).zfill(20))

def research_mark_coverage(session_id:str,source_id:str,first_message_id:str,last_message_id:str,
                           level:str,note:str)->dict[str,Any]:
    if level not in LEVELS:raise ValueError("level: screened, analyzed, verified")
    note=research.checked_text(note,4000,"Обоснование фактического покрытия",True)
    lo,hi=(reader.snowflake(x).zfill(20) for x in (first_message_id,last_message_id))
    if lo>hi:raise ValueError("Диапазон в обратном порядке.")
    with engine_db() as c:
        src=source(c,session_id,source_id);start,end=_bounds(src)
        if not start<=lo<=hi<end:raise ValueError("Диапазон за пределами выбранного источника.")
        if src["status"]!="complete" and (not src["cursor_id"] or hi>src["cursor_id"].zfill(20)):
            raise ValueError("Диапазон ещё не собран непрерывно.")
        for k in {lo,hi}:
            if not c.execute("SELECT 1 FROM research_messages WHERE session_id=? AND channel_id=? AND sort_key=?",(session_id,src["channel_id"],k)).fetchone():
                raise ValueError("Граница не является сохранённым сообщением выбранного источника.")
        c.execute("INSERT OR IGNORE INTO research_coverage_ranges VALUES(?,?,?,?,?,?,?,?)",
                  (uuid.uuid4().hex,session_id,source_id,lo,hi,LEVELS[level],note,time.time()))
    return {"session_id":session_id,"source_id":source_id,"level":level,"status":"recorded",
            "note":"Заявленное фактическое покрытие, не автоматическая канонизация."}

def research_coverage(session_id:str,offset:int=0,limit:int=50)->dict[str,Any]:
    reader.bounded(offset,0,100000);reader.bounded(limit,1,100)
    with engine_db() as c:
        s=session(c,session_id)
        sources=c.execute("SELECT * FROM research_sources WHERE session_id=? ORDER BY source_id LIMIT ? OFFSET ?",(session_id,limit,offset)).fetchall()
        total=c.execute("SELECT count(*) FROM research_sources WHERE session_id=?",(session_id,)).fetchone()[0]
        items=[]
        for src in sources:
            lo,hi=_bounds(src)
            rows=c.execute("""SELECT count(*),
              coalesce(sum(EXISTS(SELECT 1 FROM research_coverage_ranges v WHERE v.source_id=? AND v.level>=1 AND r.sort_key BETWEEN v.first_key AND v.last_key)),0),
              coalesce(sum(EXISTS(SELECT 1 FROM research_coverage_ranges v WHERE v.source_id=? AND v.level>=2 AND r.sort_key BETWEEN v.first_key AND v.last_key)),0),
              coalesce(sum(EXISTS(SELECT 1 FROM research_coverage_ranges v WHERE v.source_id=? AND v.level>=3 AND r.sort_key BETWEEN v.first_key AND v.last_key)),0)
              FROM research_messages r WHERE session_id=? AND channel_id=? AND sort_key>=? AND sort_key<?""",
              (src["source_id"],src["source_id"],src["source_id"],session_id,src["channel_id"],lo,hi)).fetchone()
            items.append({"source_id":src["source_id"],"channel_id":src["channel_id"],"channel_name":src["channel_name"],
                          "after_date":src["after_date"],"before_date":src["before_date"],"collection_status":src["status"],
                          **dict(zip(("collected","screened","analyzed","verified"),rows))})
    return {"items":items,"total":total,"next_offset":offset+limit if offset+limit<total else None,
            "legacy_checkpoint":s["last_analyzed_message_id"],"note":"Учитываются только явно отмеченные диапазоны. Старый checkpoint не переносится автоматически. У перекрывающихся источников счётчики не суммировать. verified — заявленная сверка, не канон."}

def research_coverage_ranges(session_id:str,source_id:str,offset:int=0,limit:int=50)->dict[str,Any]:
    reader.bounded(offset,0,100000);reader.bounded(limit,1,100)
    with engine_db() as c:
        source(c,session_id,source_id)
        rows=c.execute("SELECT * FROM research_coverage_ranges WHERE source_id=? ORDER BY first_key,last_key,level LIMIT ? OFFSET ?",(source_id,limit+1,offset)).fetchall()
    return {"items":[{**dict(r),"level":next(k for k,v in LEVELS.items() if v==r["level"]),
                      "first_message_id":str(int(r["first_key"])),"last_message_id":str(int(r["last_key"]))} for r in rows[:limit]],
            "next_offset":offset+limit if len(rows)>limit else None}

async def engine_loop():
    while True:
        try:
            # Backfill existing snapshots even if no archive job has been queued.
            indexed=0
            for gid in reader.configured_guilds():indexed+=archive_index_step(gid,500)["indexed_now"]
            worked=await worker_once()
            await asyncio.sleep(.2 if worked or indexed else 2)
        except asyncio.CancelledError:raise
        except Exception as exc:
            LOG.warning("Research engine tick failed: %s",type(exc).__name__)
            await asyncio.sleep(5)

def attach_worker(app):
    """Run exactly one worker per ASGI lifespan, not per MCP request."""
    old=app.router.lifespan_context
    @asynccontextmanager
    async def lifespan(app):
        async with old(app) as state:
            task=asyncio.create_task(engine_loop())
            try:yield state
            finally:
                task.cancel()
                try:await task
                except asyncio.CancelledError:pass
    app.router.lifespan_context=lifespan
    return app
