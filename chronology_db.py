"""Private metadata-only store for Eclipse chronology and proposed source edges."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
import re
import uuid
from datetime import datetime, timezone
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import discord_reader as reader

UNITS = (
    ("andross",None,"Andross: Zero Incident","cycle"),
    ("tanoass",None,"Tanoass: New Horizon","cycle"),
    ("livonia",None,"Livonia: Lost Contact","cycle"),
    ("twilight",None,"Twilight Ops","cycle"),
    ("eclipse",None,"Eclipse Protocol","cycle"),
    ("eclipse-act-1","eclipse","Act I: Hotpoint","act"),
    ("eclipse-act-2","eclipse","Act II: Ignition","act"),
    ("eclipse-act-3","eclipse","Act III","act"),
    ("eclipse-act-3-part-1","eclipse-act-3","Part I: Revolution","part"),
    ("eclipse-act-3-part-2","eclipse-act-3","Part II: Revelation","part"),
    ("eclipse-act-4","eclipse","Act IV: Crusading Monsoon","act"),
    ("eclipse-act-4-part-1","eclipse-act-4","Part I: Fiji","part"),
    ("eclipse-act-4-part-2","eclipse-act-4","Part II: Tanoass","part"),
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS story_units (
    id TEXT PRIMARY KEY, parent_id TEXT REFERENCES story_units(id),
    title TEXT NOT NULL, kind TEXT NOT NULL, sequence INTEGER NOT NULL,
    real_start TEXT, real_end TEXT, world_start TEXT, world_end TEXT,
    date_status TEXT NOT NULL DEFAULT 'unknown'
);
CREATE TABLE IF NOT EXISTS source_segments (
    id TEXT PRIMARY KEY, guild_id TEXT NOT NULL, channel_id TEXT NOT NULL,
    requested_start TEXT NOT NULL, requested_end TEXT NOT NULL,
    first_message_id TEXT NOT NULL, last_message_id TEXT NOT NULL,
    metadata_json TEXT NOT NULL, observed_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS probe_cache (
    guild_id TEXT NOT NULL, channel_id TEXT NOT NULL,
    start TEXT NOT NULL, end TEXT NOT NULL,
    metadata_json TEXT NOT NULL, observed_at REAL NOT NULL,
    PRIMARY KEY (guild_id,channel_id,start,end)
);
CREATE TABLE IF NOT EXISTS unit_segments (
    unit_id TEXT NOT NULL REFERENCES story_units(id),
    segment_id TEXT NOT NULL REFERENCES source_segments(id),
    status TEXT NOT NULL DEFAULT 'proposed', note TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    PRIMARY KEY (unit_id,segment_id)
);
CREATE TABLE IF NOT EXISTS period_proposals (
    id TEXT PRIMARY KEY, unit_id TEXT NOT NULL REFERENCES story_units(id),
    real_start TEXT, real_end TEXT, world_start TEXT, world_end TEXT,
    source_urls_json TEXT NOT NULL, note TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'proposed',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS period_unit_idx ON period_proposals(unit_id);
CREATE INDEX IF NOT EXISTS source_channel_idx ON source_segments(guild_id,channel_id);
CREATE INDEX IF NOT EXISTS unit_segment_idx ON unit_segments(segment_id);
"""


@contextmanager
def db():
    path=Path(os.environ.get("ECLIPSE_CHRONOLOGY_DB","/data/eclipse-chronology/chronology.sqlite3"))
    path.parent.mkdir(parents=True,exist_ok=True)
    conn=sqlite3.connect(path,timeout=10)
    conn.row_factory=sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.executescript(SCHEMA)
        conn.executemany("INSERT OR IGNORE INTO story_units(id,parent_id,title,kind,sequence) VALUES(?,?,?,?,?)",
                         [(*u,n) for n,u in enumerate(UNITS)])
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def cache_get(guild_id:str, channel_id:str, start:str,end:str) -> dict[str,Any]|None:
    with db() as c:
        row=c.execute("SELECT metadata_json,observed_at FROM probe_cache WHERE guild_id=? AND channel_id=? AND start=? AND end=?",
                      (guild_id,channel_id,start,end)).fetchone()
    now=time.time()
    # Historical windows can be reused for a month. Recent ones expire sooner.
    historical=datetime.fromisoformat(end).timestamp()<now-30*86400
    ttl=30*86400 if historical else 3600
    if not row or now-row["observed_at"]>ttl:return None
    data=json.loads(row["metadata_json"])
    return {**data,"cached":True}


def cache_store(guild_id:str,channel_id:str,start:str,end:str,item:dict[str,Any])->dict[str,Any]:
    now=time.time()
    data={**item,"cached":False,"observed_at_unix":now}
    with db() as c:
        if data.get("status")=="active_in_period":
            # Include endpoint IDs in the key: a later refresh must not silently
            # change the evidence attached to an existing proposal.
            material=json.dumps([guild_id,channel_id,start,end,data["first_message_id"],data["last_message_id"]])
            seg=hashlib.sha256(material.encode()).hexdigest()[:32]
            data["segment_id"]=seg
            c.execute("""INSERT INTO source_segments VALUES(?,?,?,?,?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET metadata_json=excluded.metadata_json,observed_at=excluded.observed_at""",
                (seg,guild_id,channel_id,start,end,data["first_message_id"],data["last_message_id"],json.dumps(data,ensure_ascii=False),now))
        c.execute("""INSERT INTO probe_cache VALUES(?,?,?,?,?,?)
            ON CONFLICT(guild_id,channel_id,start,end) DO UPDATE SET
            metadata_json=excluded.metadata_json, observed_at=excluded.observed_at""",
            (guild_id,channel_id,start,end,json.dumps(data,ensure_ascii=False),now))
    return data


def list_story_units()->dict[str,Any]:
    """The author-specified story structure. Dates are not invented."""
    with db() as c:rows=c.execute("SELECT * FROM story_units ORDER BY sequence").fetchall()
    return {"items":[dict(r) for r in rows]}


def link_source_candidate(unit_id:str,segment_id:str,note:str="")->dict[str,Any]:
    """Create a proposed local edge; it is not canon or approval of the dates."""
    if len(note)>2000:raise ValueError("Комментарий не длиннее 2000 символов.")
    with db() as c:
        if not c.execute("SELECT 1 FROM story_units WHERE id=?",(unit_id,)).fetchone():
            raise ValueError("Неизвестный сюжетный узел. Используйте list_story_units.")
        seg=c.execute("SELECT guild_id FROM source_segments WHERE id=?",(segment_id,)).fetchone()
        if not seg:raise ValueError("Неизвестный диапазон. Сначала find_sources.")
        reader.allowed_guild(seg["guild_id"])
        c.execute("INSERT OR IGNORE INTO unit_segments(unit_id,segment_id,status,note,created_at) VALUES(?,?,'proposed',?,?)",
                  (unit_id,segment_id,note,time.time()))
        row=c.execute("SELECT * FROM unit_segments WHERE unit_id=? AND segment_id=?",(unit_id,segment_id)).fetchone()
    return dict(row)


def list_unit_sources(unit_id:str,offset:int=0,limit:int=50)->dict[str,Any]:
    reader.bounded(offset,0,100000);reader.bounded(limit,1,100)
    guilds=sorted(reader.configured_guilds())
    if not guilds:return {"items":[],"next_offset":None,"total":0}
    where="u.unit_id=? AND s.guild_id IN ("+",".join("?" for _ in guilds)+")"
    with db() as c:
        if not c.execute("SELECT 1 FROM story_units WHERE id=?",(unit_id,)).fetchone():raise ValueError("Неизвестный сюжетный узел.")
        total=c.execute("SELECT count(*) FROM unit_segments u JOIN source_segments s ON s.id=u.segment_id WHERE "+where,[unit_id,*guilds]).fetchone()[0]
        rows=c.execute("SELECT u.*,s.metadata_json FROM unit_segments u JOIN source_segments s ON s.id=u.segment_id WHERE "+where+
                       " ORDER BY s.requested_start,s.channel_id,u.segment_id LIMIT ? OFFSET ?",[unit_id,*guilds,limit,offset]).fetchall()
    return {"items":[{**json.loads(r["metadata_json"]),"unit_id":r["unit_id"],"status":r["status"],"note":r["note"]} for r in rows],
            "total":total,"next_offset":offset+limit if offset+limit<total else None}

def _parse_real(value:str|None)->datetime|None:
    if value is None:return None
    d=datetime.fromisoformat(value.replace("Z","+00:00"))
    return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def propose_unit_period(unit_id:str,real_start:str|None=None,real_end:str|None=None,
                        world_start:str|None=None,world_end:str|None=None,
                        source_urls:list[str]|None=None,note:str="")->dict[str,Any]:
    """Record a non-canonical date hypothesis; preserve alternatives."""
    if not any((real_start,real_end,world_start,world_end)):raise ValueError("Укажите хотя бы одну дату.")
    a,b=_parse_real(real_start),_parse_real(real_end)
    if a is not None and b is not None and a>=b:raise ValueError("Начало должно предшествовать концу.")
    for value in (world_start,world_end):
        if value is not None and (len(value)>64 or not value.strip()):raise ValueError("Слишком длинная игровая дата.")
    urls=list(dict.fromkeys(source_urls or []))
    if len(urls)>20 or len(note)>4000:raise ValueError("Максимум 20 ссылок и 4000 символов примечания.")
    if not urls and not note.strip():raise ValueError("Нужна ссылка на источник либо примечание об основании гипотезы.")
    for url in urls:
        m=re.fullmatch(r"https://discord\.com/channels/([0-9]+)/([0-9]+)/([0-9]+)",url)
        if not m:raise ValueError("Ожидается прямой URL сообщения Discord.")
        reader.allowed_guild(m.group(1))
        reader.snowflake(m.group(2));reader.snowflake(m.group(3))
    proposal_id=uuid.uuid4().hex
    with db() as c:
        if not c.execute("SELECT 1 FROM story_units WHERE id=?",(unit_id,)).fetchone():raise ValueError("Неизвестный сюжетный узел.")
        c.execute("INSERT INTO period_proposals VALUES(?,?,?,?,?,?,?,?,'proposed',?)",
                  (proposal_id,unit_id,real_start,real_end,world_start,world_end,json.dumps(urls),note,time.time()))
    return {"proposal_id":proposal_id,"unit_id":unit_id,"status":"proposed"}


def list_unit_periods(unit_id:str,offset:int=0,limit:int=50)->dict[str,Any]:
    reader.bounded(offset,0,100000);reader.bounded(limit,1,100)
    with db() as c:
        if not c.execute("SELECT 1 FROM story_units WHERE id=?",(unit_id,)).fetchone():raise ValueError("Неизвестный сюжетный узел.")
        rows=c.execute("SELECT * FROM period_proposals WHERE unit_id=? ORDER BY created_at,id",(unit_id,)).fetchall()
    # Hide links to servers no longer approved, including their associated notes.
    allowed=reader.configured_guilds()
    items=[]
    for row in rows:
        item=dict(row);urls=json.loads(item.pop("source_urls_json"))
        if any(u.split("/")[4] not in allowed for u in urls):continue
        item["source_urls"]=urls;items.append(item)
    return {"items":items[offset:offset+limit],"total":len(items),"next_offset":offset+limit if offset+limit<len(items) else None}
