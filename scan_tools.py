"""Resumable metadata-only source census. All state persists in SQLite."""
from __future__ import annotations

import json
import os
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import discord_reader as reader
import discord_rest as rest
import source_discovery as discovery

SCHEMA="""
CREATE TABLE IF NOT EXISTS scans(
 scan_id TEXT PRIMARY KEY,guild_id TEXT NOT NULL,after_date TEXT NOT NULL,before_date TEXT NOT NULL,
 parent_id TEXT,include_archived INTEGER NOT NULL,include_joined_private INTEGER NOT NULL,
 skipped_newer INTEGER NOT NULL,created_at REAL NOT NULL,updated_at REAL NOT NULL,
 lease_token TEXT,lease_until REAL
);
CREATE TABLE IF NOT EXISTS scan_jobs(
 scan_id TEXT NOT NULL REFERENCES scans(scan_id),kind TEXT NOT NULL,target_id TEXT NOT NULL,
 status TEXT NOT NULL DEFAULT 'pending',cursor TEXT,error TEXT,
 PRIMARY KEY(scan_id,kind,target_id)
);
CREATE TABLE IF NOT EXISTS scan_items(
 scan_id TEXT NOT NULL REFERENCES scans(scan_id),channel_id TEXT NOT NULL,status TEXT NOT NULL,
 data_json TEXT NOT NULL,PRIMARY KEY(scan_id,channel_id)
);
CREATE INDEX IF NOT EXISTS scan_jobs_state ON scan_jobs(scan_id,status,kind);
CREATE INDEX IF NOT EXISTS scan_items_state ON scan_items(scan_id,status);
"""
ARCHIVE_TYPES={0,5,15,16}
ERRORS={"error","inconsistent_endpoints"}

@contextmanager
def db():
    path=Path(os.environ.get("ECLIPSE_SCAN_DB","/data/eclipse-chronology/scans.sqlite3"))
    path.parent.mkdir(parents=True,exist_ok=True)
    conn=sqlite3.connect(path,timeout=10);conn.row_factory=sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.executescript(SCHEMA)
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback();raise
    finally:conn.close()

def scan(conn,sid):
    row=conn.execute("SELECT * FROM scans WHERE scan_id=?",(sid,)).fetchone()
    if not row:raise ValueError("Сканирование не найдено.")
    reader.allowed_guild(row["guild_id"])
    return dict(row)

def summary(conn,sid):
    row=scan(conn,sid)
    row.pop("lease_token");row.pop("lease_until")
    counts={(r[0],r[1]):r[2] for r in conn.execute(
        "SELECT kind,status,count(*) FROM scan_jobs WHERE scan_id=? GROUP BY kind,status",(sid,))}
    pending_probes=counts.get(("probe","pending"),0)
    pending_archives=sum(n for (k,s),n in counts.items() if k!="probe" and s=="pending")
    errors=sum(n for (k,s),n in counts.items() if s=="error")
    states={r[0]:r[1] for r in conn.execute("SELECT status,count(*) FROM scan_items WHERE scan_id=? GROUP BY status",(sid,))}
    row.update(status="pending" if pending_probes+pending_archives else ("complete_with_errors" if errors else "complete"),
               pending_probes=pending_probes,pending_archives=pending_archives,
               checked_channels=sum(states.values()),matches=states.get("active_in_period",0),
               item_states=states,error_jobs=errors,
               completed_archive_jobs=sum(n for (k,s),n in counts.items() if k!="probe" and s=="complete"),
               note="Только доступные метаданные; совпадение периода не доказывает принадлежность к сюжету.")
    return row

async def scan_start(guild_id:str,after_date:str,before_date:str,parent_id:str|None=None,
                     include_archived:bool=True,include_joined_private:bool=False)->dict[str,Any]:
    guild_id=reader.allowed_guild(guild_id);a,b=discovery.utc(after_date),discovery.utc(before_date)
    if a>=b:raise ValueError("Начало должно предшествовать концу.")
    if include_joined_private and not include_archived:raise ValueError("Приватные архивы требуют include_archived.")
    raw=await reader.request(f"/guilds/{guild_id}/channels")
    active=await reader.request(f"/guilds/{guild_id}/threads/active")
    catalog={reader.snowflake(str(ch["id"])):ch for ch in [*raw,*active.get("threads",[])]}
    if parent_id is not None:
        reader.snowflake(parent_id)
        if parent_id not in catalog:raise ValueError("Родитель отсутствует в каталоге сервера.")
    def under(ch):
        if parent_id is None:return True
        seen=set()
        while ch and ch["id"] not in seen:
            cid=ch["id"]
            if cid==parent_id:return True
            seen.add(cid);ch=catalog.get(ch.get("parent_id"))
        return False
    jobs=[];skipped=0
    for ch in sorted(catalog.values(),key=lambda ch:int(ch["id"])):
        if not under(ch):continue
        kind=ch["type"];readable=kind in rest.TEXT_CHANNEL_TYPES
        archive=include_archived and kind in ARCHIVE_TYPES
        if not(readable or archive):continue
        if discovery.utc(discovery.creation_time(ch["id"]))>=b:
            skipped+=1;continue
        if readable:jobs.append(("probe",ch["id"]))
        if archive:jobs.append(("public",ch["id"]))
        if archive and include_joined_private and kind==0:jobs.append(("joined_private",ch["id"]))
    sid=uuid.uuid4().hex;now=time.time()
    with db() as c:
        c.execute("INSERT INTO scans VALUES(?,?,?,?,?,?,?,?,?,?,NULL,NULL)",
                  (sid,guild_id,a.isoformat(),b.isoformat(),parent_id,int(include_archived),int(include_joined_private),skipped,now,now))
        c.executemany("INSERT INTO scan_jobs(scan_id,kind,target_id) VALUES(?,?,?)",
                      [(sid,k,cid) for k,cid in jobs])
        return summary(c,sid)

def scan_get(scan_id:str)->dict[str,Any]:
    with db() as c:return summary(c,scan_id)

def scan_list(guild_id:str,offset:int=0,limit:int=20)->dict[str,Any]:
    guild_id=reader.allowed_guild(guild_id);reader.bounded(offset,0,100000);reader.bounded(limit,1,50)
    with db() as c:
        total=c.execute("SELECT count(*) FROM scans WHERE guild_id=?",(guild_id,)).fetchone()[0]
        ids=c.execute("SELECT scan_id FROM scans WHERE guild_id=? ORDER BY updated_at DESC,scan_id LIMIT ? OFFSET ?",(guild_id,limit,offset)).fetchall()
        return {"items":[summary(c,r[0]) for r in ids],"total":total,"next_offset":offset+limit if offset+limit<total else None}

def lease_check(c,sid,token):
    current=scan(c,sid)
    if current["lease_token"]!=token:raise RuntimeError("Сканирование уже продолжено другим вызовом.")
    c.execute("UPDATE scans SET lease_until=?,updated_at=? WHERE scan_id=?",(time.time()+600,time.time(),sid))

def save_item(c,sid,item):
    cid=reader.snowflake(item["channel_id"]);status=item["status"]
    # Reappearance in the active and archived catalog must not overwrite
    # already recorded successful evidence with a transient read error.
    if status in ERRORS:
        prev=c.execute("SELECT status FROM scan_items WHERE scan_id=? AND channel_id=?",(sid,cid)).fetchone()
        if prev and prev[0] not in ERRORS:return False
    c.execute("""INSERT INTO scan_items VALUES(?,?,?,?) ON CONFLICT(scan_id,channel_id)
      DO UPDATE SET status=excluded.status,data_json=excluded.data_json""",
      (sid,cid,status,json.dumps(item,ensure_ascii=False)))
    return status in ERRORS

def row_items(result):
    return [*result["matches"],*result["nonmatching"],*result["errors"]]

async def scan_step(scan_id:str,max_batches:int=2,batch_size:int=12)->dict[str,Any]:
    reader.bounded(max_batches,1,4);reader.bounded(batch_size,1,12)
    token=uuid.uuid4().hex
    with db() as c:
        s=scan(c,scan_id)
        if s["lease_token"] and (s["lease_until"] or 0)>time.time():
            raise RuntimeError("Сканирование уже выполняется. Дождитесь окончания вызова.")
        c.execute("UPDATE scans SET lease_token=?,lease_until=? WHERE scan_id=?",(token,time.time()+600,scan_id))
    try:
        for _ in range(max_batches):
            with db() as c:
                lease_check(c,scan_id,token)
                jobs=c.execute("SELECT * FROM scan_jobs WHERE scan_id=? AND status='pending' AND kind='probe' ORDER BY rowid LIMIT ?",(scan_id,batch_size)).fetchall()
                archive=None if jobs else c.execute("SELECT * FROM scan_jobs WHERE scan_id=? AND status='pending' AND kind!='probe' ORDER BY rowid LIMIT 1",(scan_id,)).fetchone()
            if jobs:
                ids=[r["target_id"] for r in jobs]
                ret=await discovery.find_sources(s["guild_id"],s["after_date"],s["before_date"],channel_ids=ids,limit=batch_size)
                items=row_items(ret)
                if {i["channel_id"] for i in items}!=set(ids):raise RuntimeError("Неполная страница проверки каналов.")
                with db() as c:
                    lease_check(c,scan_id,token)
                    for item in items:
                        err=save_item(c,scan_id,item)
                        c.execute("UPDATE scan_jobs SET status=?,error=? WHERE scan_id=? AND kind='probe' AND target_id=?",
                                  ("error" if err else "complete",item.get("error") or item.get("reason") if err else None,scan_id,item["channel_id"]))
            elif archive:
                k,cid,cursor=archive["kind"],archive["target_id"],archive["cursor"]
                try:
                    ret=await discovery.find_sources(s["guild_id"],s["after_date"],s["before_date"],
                          archived_parent_id=cid,archive_kind=k,archive_before=cursor,limit=batch_size)
                    nxt,more=ret.get("next_archive_before"),ret.get("archive_has_more")
                    if more and (not nxt or nxt==cursor):raise RuntimeError("Архив не продвинул курсор.")
                except (RuntimeError,PermissionError,ValueError) as exc:
                    with db() as c:
                        lease_check(c,scan_id,token)
                        c.execute("UPDATE scan_jobs SET status='error',error=? WHERE scan_id=? AND kind=? AND target_id=?",
                                  (str(exc)[:240],scan_id,k,cid))
                    continue
                with db() as c:
                    lease_check(c,scan_id,token)
                    for item in row_items(ret):
                        err=save_item(c,scan_id,item)
                        if err:
                            c.execute("""INSERT INTO scan_jobs(scan_id,kind,target_id,status,error) VALUES(?,'probe',?,'error',?)
                              ON CONFLICT(scan_id,kind,target_id) DO UPDATE SET status='error',error=excluded.error""",
                               (scan_id,item["channel_id"],item.get("error") or item.get("reason")))
                        else:
                            c.execute("UPDATE scan_jobs SET status='complete',error=NULL WHERE scan_id=? AND kind='probe' AND target_id=?",(scan_id,item["channel_id"]))
                    c.execute("UPDATE scan_jobs SET status=?,cursor=?,error=NULL WHERE scan_id=? AND kind=? AND target_id=?",
                              ("pending" if more else "complete",nxt,scan_id,k,cid))
            else:break
        return scan_get(scan_id)
    finally:
        with db() as c:
            c.execute("UPDATE scans SET lease_token=NULL,lease_until=NULL WHERE scan_id=? AND lease_token=?",(scan_id,token))

def scan_results(scan_id:str,kind:str="matches",offset:int=0,limit:int=25)->dict[str,Any]:
    reader.bounded(offset,0,100000);reader.bounded(limit,1,50)
    conditions={"matches":"status='active_in_period'","nonmatching":"status NOT IN ('active_in_period','error','inconsistent_endpoints')",
                "errors":"status IN ('error','inconsistent_endpoints')","all":"1=1"}
    if kind not in {*conditions,"archive_errors"}:raise ValueError("kind: matches, nonmatching, errors, all, archive_errors.")
    with db() as c:
        scan(c,scan_id)
        if kind=="archive_errors":
            where="scan_id=? AND kind!='probe' AND status='error'"
            total=c.execute("SELECT count(*) FROM scan_jobs WHERE "+where,(scan_id,)).fetchone()[0]
            rows=c.execute("SELECT kind,target_id,cursor,error FROM scan_jobs WHERE "+where+" ORDER BY kind,target_id LIMIT ? OFFSET ?",(scan_id,limit,offset)).fetchall()
            items=[dict(r) for r in rows]
        else:
            where="scan_id=? AND "+conditions[kind]
            total=c.execute("SELECT count(*) FROM scan_items WHERE "+where,(scan_id,)).fetchone()[0]
            rows=c.execute("SELECT data_json FROM scan_items WHERE "+where+" ORDER BY length(channel_id),channel_id LIMIT ? OFFSET ?",(scan_id,limit,offset)).fetchall()
            items=[json.loads(r[0]) for r in rows]
        return {"scan_id":scan_id,"items":items,"total":total,"next_offset":offset+limit if offset+limit<total else None}

def scan_retry_errors(scan_id:str)->dict[str,Any]:
    with db() as c:
        s=scan(c,scan_id)
        if s["lease_token"] and (s["lease_until"] or 0)>time.time():raise RuntimeError("Сканирование выполняется.")
        c.execute("UPDATE scan_jobs SET status='pending',error=NULL WHERE scan_id=? AND status='error'",(scan_id,))
        c.execute("UPDATE scans SET updated_at=? WHERE scan_id=?",(time.time(),scan_id))
        return summary(c,scan_id)
