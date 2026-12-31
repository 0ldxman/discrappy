"""Build one immutable Ladybug graph + SQLite FTS5 search snapshot."""
from __future__ import annotations
import json,os,sqlite3
from pathlib import Path
from contextlib import contextmanager

def memory_bytes():
    mb=int(os.getenv("ECLIPSE_LORE_LBUG_MEMORY_MB","128"))
    if not 64<=mb<=2048:raise ValueError("ECLIPSE_LORE_LBUG_MEMORY_MB: 64–2048.")
    return mb*1024*1024

@contextmanager
def graph(path:Path,read_only=False):
    import ladybug as lb
    db=lb.Database(str(path),read_only=read_only,buffer_pool_size=memory_bytes(),max_num_threads=2)
    try:
        conn=lb.Connection(db,num_threads=2)
        try:yield conn
        finally:conn.close()
    finally:db.close()

def build_snapshot(directory:Path,model:dict):
    nodes,edges=model["nodes"],model["edges"]
    with graph(directory/"graph.lbdb") as c:
        c.execute("CREATE NODE TABLE Entity(id STRING PRIMARY KEY,title STRING,kind STRING,path STRING)")
        c.execute("CREATE REL TABLE Relation(FROM Entity TO Entity,kind STRING,source_path STRING)")
        for n in nodes:
            c.execute("CREATE (:Entity {id:$id,title:$title,kind:$kind,path:$path})",
                      {"id":n["id"],"title":n["title"],"kind":n["type"],"path":n["path"]})
        for e in edges:
            c.execute("MATCH (a:Entity {id:$src}),(b:Entity {id:$dst}) CREATE (a)-[:Relation {kind:$kind,source_path:$path}]->(b)",
                      {"src":e["from_id"],"dst":e["to_id"],"kind":e["kind"],"path":e["source_path"]})
        got=list(c.execute("MATCH (n:Entity) RETURN count(n)"))[0][0]
        rel=list(c.execute("MATCH ()-[r:Relation]->() RETURN count(r)"))[0][0]
        if got!=len(nodes) or rel!=len(edges):raise RuntimeError("Проверка количества узлов/связей не прошла.")
    db=sqlite3.connect(directory/"search.sqlite3")
    try:
        db.executescript("""
        CREATE TABLE notes(id TEXT PRIMARY KEY,title TEXT NOT NULL,kind TEXT NOT NULL,path TEXT NOT NULL,
            aliases_json TEXT NOT NULL,props_json TEXT NOT NULL,body TEXT NOT NULL,sources_json TEXT NOT NULL);
        CREATE VIRTUAL TABLE search USING fts5(id UNINDEXED,title,aliases,body,tokenize='unicode61');
        """)
        db.executemany("INSERT INTO notes VALUES(?,?,?,?,?,?,?,?)",[(n["id"],n["title"],n["type"],n["path"],
            json.dumps(n["aliases"],ensure_ascii=False),json.dumps(n["properties"],ensure_ascii=False),n["text"],json.dumps(n["sources"],ensure_ascii=False)) for n in nodes])
        db.executemany("INSERT INTO search VALUES(?,?,?,?)",[(n["id"],n["title"]," ".join(n["aliases"]),n["text"]) for n in nodes])
        db.commit()
        if db.execute("SELECT count(*) FROM notes").fetchone()[0]!=len(nodes):raise RuntimeError("Ошибка проверки поискового индекса.")
    finally:db.close()
