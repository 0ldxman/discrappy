"""Private persistent event drafts and immutable Discord snapshots."""
from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path
from contextlib import contextmanager

import discord_reader as reader

SCHEMA = """
CREATE TABLE IF NOT EXISTS research_sessions(
    session_id TEXT PRIMARY KEY, guild_id TEXT NOT NULL, title TEXT NOT NULL,
    question TEXT NOT NULL, unit_id TEXT, stage TEXT NOT NULL DEFAULT 'discovery',
    checkpoint TEXT NOT NULL DEFAULT '', next_action TEXT NOT NULL DEFAULT '',
    last_analyzed_message_id TEXT,
    created_at REAL NOT NULL, updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS research_sources(
    source_id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES research_sessions(session_id),
    channel_id TEXT NOT NULL, channel_name TEXT NOT NULL, after_date TEXT NOT NULL,
    before_date TEXT NOT NULL, note TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
    cursor_id TEXT, fetched INTEGER NOT NULL DEFAULT 0,
    UNIQUE(session_id,channel_id,after_date,before_date)
);
CREATE TABLE IF NOT EXISTS research_messages(
    session_id TEXT NOT NULL REFERENCES research_sessions(session_id), message_id TEXT NOT NULL,
    sort_key TEXT NOT NULL, channel_id TEXT NOT NULL, timestamp TEXT NOT NULL,
    snapshot_json TEXT NOT NULL, captured_at REAL NOT NULL, PRIMARY KEY(session_id,message_id)
);
CREATE INDEX IF NOT EXISTS research_messages_order ON research_messages(session_id,sort_key);
CREATE TABLE IF NOT EXISTS research_findings(
    finding_id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES research_sessions(session_id),
    kind TEXT NOT NULL, summary TEXT NOT NULL, world_date TEXT, participants_json TEXT NOT NULL,
    certainty TEXT NOT NULL, note TEXT NOT NULL, evidence_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'draft', created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS research_findings_session ON research_findings(session_id,created_at);
CREATE TABLE IF NOT EXISTS research_relations(
    relation_id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES research_sessions(session_id),
    from_finding_id TEXT NOT NULL REFERENCES research_findings(finding_id),
    to_finding_id TEXT NOT NULL REFERENCES research_findings(finding_id),
    relation TEXT NOT NULL, certainty TEXT NOT NULL,note TEXT NOT NULL,evidence_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'draft',created_at REAL NOT NULL
);
"""

@contextmanager
def db():
    path=Path(os.environ.get("ECLIPSE_RESEARCH_DB","/data/eclipse-chronology/research.sqlite3"))
    path.parent.mkdir(parents=True,exist_ok=True)
    conn=sqlite3.connect(path,timeout=10)
    conn.row_factory=sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.executescript(SCHEMA)
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

def session(conn,session_id):
    row=conn.execute("SELECT * FROM research_sessions WHERE session_id=?",(session_id,)).fetchone()
    if not row:raise ValueError("Исследование не найдено.")
    reader.allowed_guild(row["guild_id"])
    return dict(row)

def source(conn,session_id,source_id):
    session(conn,session_id)
    row=conn.execute("SELECT * FROM research_sources WHERE session_id=? AND source_id=?",(session_id,source_id)).fetchone()
    if not row:raise ValueError("Источник не принадлежит исследованию.")
    return dict(row)

def store_message(conn,session_id,guild_id,message):
    mid=reader.snowflake(message["id"]);cid=reader.snowflake(message["channel_id"])
    if message.get("guild_id")!=guild_id:raise PermissionError("Сообщение относится к другому серверу.")
    expected=f"https://discord.com/channels/{guild_id}/{cid}/{mid}"
    if message.get("url")!=expected:raise ValueError("Некорректная ссылка оригинала.")
    cur=conn.execute("INSERT OR IGNORE INTO research_messages VALUES(?,?,?,?,?,?,?)",
      (session_id,mid,mid.zfill(20),cid,message["timestamp"],json.dumps(message,ensure_ascii=False),time.time()))
    return cur.rowcount

def touch(conn,session_id):
    conn.execute("UPDATE research_sessions SET updated_at=? WHERE session_id=?",(time.time(),session_id))
