"""Protected bounded canon retrieval. No untrusted Cypher, no Git writes."""
from __future__ import annotations
import asyncio,json,os,re,shutil,sqlite3,threading,time,uuid
from pathlib import Path
from typing import Any
from urllib.parse import quote

import lore_reader as reader
import lore_index as index

LOCK=threading.RLock()
SCHEMA=1

def root():return Path(os.getenv("ECLIPSE_LORE_DATA","/data/eclipse-chronology/lore"))
def configured():return bool(os.getenv("ECLIPSE_LORE_LOCAL_REPO") or (os.getenv("ECLIPSE_LORE_SSH_KEY") and os.getenv("ECLIPSE_LORE_KNOWN_HOSTS")))
def read_json(path):
    if not path.exists():return None
    return json.loads(path.read_text(encoding="utf-8"))
def write_json(path,value):
    temp=path.with_name(path.name+"."+uuid.uuid4().hex+".tmp")
    temp.write_text(json.dumps(value,ensure_ascii=False,indent=2),encoding="utf-8")
    os.replace(temp,path)
def manifest():return read_json(root()/"current.json")
def last_attempt():return read_json(root()/"last_attempt.json")
def status_sync()->dict[str,Any]:
    with LOCK:
        m=manifest();a=last_attempt()
        return {"configured":configured(),"status":"ready" if m else "not_indexed",
                "commit":m.get("commit") if m else None,"nodes":m.get("nodes",0) if m else 0,
                "edges":m.get("edges",0) if m else 0,"last_attempt":a,"repository":reader.REPO,
                "scope":"Только утверждённые Markdown из 01 - Канон, локальный производный индекс."}

def record_attempt(data,record):
    write_json(data/"last_attempt.json",{**record,"checked_at":time.time()})

def refresh_sync()->dict[str,Any]:
    with LOCK:
        data=root();data.mkdir(parents=True,exist_ok=True)
        old=manifest();stage=None;commit=None
        try:
            if not configured():raise RuntimeError("Не настроен путь Git или SSH deploy key.")
            repo,commit=reader.git_source(data)
            if old and commit==old["commit"] and old.get("schema")==SCHEMA and (data/old["snapshot"]/"graph.lbdb").exists() and (data/old["snapshot"]/"search.sqlite3").exists():
                result={"status":"ready","commit":commit,"changed":False,"nodes":old["nodes"],"edges":old["edges"]}
                record_attempt(data,result);return result
            _,raw=reader.git_notes(repo,commit)
            model=reader.parse_notes(raw)
            if model["errors"]:
                result={"status":"invalid","commit":commit,"current_commit":old.get("commit") if old else None,
                        "error_count":len(model["errors"]),"errors":model["errors"][:50],"warnings":model["warnings"][:50]}
                record_attempt(data,result);return result
            stage=data/("snapshot-"+uuid.uuid4().hex);stage.mkdir()
            index.build_snapshot(stage,model)
            new={"schema":SCHEMA,"commit":commit,"snapshot":stage.name,"nodes":len(model["nodes"]),
                 "edges":len(model["edges"]),"warnings_count":len(model["warnings"]),"indexed_at":time.time()}
            write_json(data/"current.json",new)
            stage=None
            result={"status":"ready","commit":commit,"changed":True,"nodes":new["nodes"],"edges":new["edges"],
                    "warning_count":new["warnings_count"],"warnings":model["warnings"][:50]}
            record_attempt(data,result)
            # Retain this and the previous derived snapshot; never touch Git or other databases.
            keep={new["snapshot"],old.get("snapshot") if old else None}
            for p in data.iterdir():
                if p.name not in keep and re.fullmatch(r"snapshot-[0-9a-f]{32}",p.name) and p.is_dir() and not p.is_symlink():
                    shutil.rmtree(p,ignore_errors=True)
            return result
        except Exception as e:
            result={"status":"error","commit":commit,"current_commit":old.get("commit") if old else None,
                    "error":str(e)[:300]}
            record_attempt(data,result);return result
        finally:
            if stage and stage.exists():shutil.rmtree(stage,ignore_errors=True)

def current():
    # Refresh lazily while used; avoid repeatedly hitting GitHub during a chat.
    with LOCK:
        if not configured():raise RuntimeError("Доступ к репозиторию не настроен.")
        m=manifest();a=last_attempt()
        ttl=max(30,int(os.getenv("ECLIPSE_LORE_REFRESH_SECONDS","300")))
        if configured() and (not a or time.time()-a.get("checked_at",0)>=ttl):
            refresh_sync();m=manifest();a=last_attempt()
        if not m:raise RuntimeError("Индекс лора пока не готов. Вызовите lore_refresh и проверьте lore_index_status.")
        name=m["snapshot"]
        if not re.fullmatch(r"snapshot-[0-9a-f]{32}",name):raise RuntimeError("Некорректный снимок индекса.")
        directory=root()/name
        if not (directory/"graph.lbdb").exists() or not (directory/"search.sqlite3").exists():raise RuntimeError("Файлы индекса отсутствуют; вызовите lore_refresh.")
        return m,directory, None if not a or a.get("status")=="ready" else {"status":a.get("status"),"attempted_commit":a.get("commit")}

def link(commit,path):
    return f"https://github.com/{reader.REPO}/blob/{commit}/"+quote(path)
def sql(directory):
    c=sqlite3.connect((directory/"search.sqlite3").resolve().as_uri()+"?mode=ro",uri=True)
    c.row_factory=sqlite3.Row
    return c
def safe_limit(value,lo,hi):
    if not lo<=value<=hi:raise ValueError(f"Допустимый диапазон {lo}–{hi}.")
def entity_brief(row,commit):
    return {"id":row["id"],"title":row["title"],"type":row["kind"],"path":row["path"],"url":link(commit,row["path"])}

def search_sync(query:str,entity_type:str|None=None,limit:int=15)->dict[str,Any]:
    if len(query)>300:raise ValueError("Запрос до 300 символов.")
    safe_limit(limit,1,30)
    if entity_type is not None and entity_type not in reader.KINDS:raise ValueError("Неизвестный тип сущности.")
    words=list(dict.fromkeys(re.findall(r"[^\W_]+",query,flags=re.UNICODE)))[:20]
    if not words:raise ValueError("Введите имя или ключевые слова.")
    with LOCK:
        m,d,warning=current();conn=sql(d)
        try:
            def fetch(sep):
                expr=sep.join('"'+w.replace('"','""')+'"' for w in words)
                return conn.execute("""SELECT n.*,snippet(search,3,'[',']',' … ',24) AS snippet,
                      bm25(search,0,8,5,1) AS score
                    FROM search JOIN notes n ON n.id=search.id
                    WHERE search MATCH ? AND (? IS NULL OR n.kind=?)
                    ORDER BY score,n.title LIMIT ?""",(expr,entity_type,entity_type,limit)).fetchall()
            rows=fetch(" AND ");mode="all_terms"
            if not rows and len(words)>1:rows=fetch(" OR ");mode="any_term"
            items=[{**entity_brief(r,m["commit"]),"aliases":json.loads(r["aliases_json"]),"snippet":r["snippet"][:600]} for r in rows]
            return {"commit":m["commit"],"items":items,"mode":mode,"index_warning":warning}
        finally:conn.close()

def get_sync(entity_id:str,offset:int=0,max_chars:int=12000)->dict[str,Any]:
    safe_limit(offset,0,4_000_000);safe_limit(max_chars,100,20000)
    with LOCK:
        m,d,warning=current();c=sql(d)
        try:r=c.execute("SELECT * FROM notes WHERE id=?",(entity_id,)).fetchone()
        finally:c.close()
        if not r:raise ValueError("Сущность не найдена.")
        body=r["body"]
        return {**entity_brief(r,m["commit"]),"commit":m["commit"],"properties":json.loads(r["props_json"]),
                "external_links":json.loads(r["sources_json"]),"text":body[offset:offset+max_chars],
                "next_offset":offset+max_chars if offset+max_chars<len(body) else None,"index_warning":warning}

def neighbors_sync(entity_id:str,depth:int=1,limit:int=30,relation_kinds:list[str]|None=None)->dict[str,Any]:
    safe_limit(depth,1,3);safe_limit(limit,1,50)
    allowed={x.upper() for x in reader.LINKS}|{"MENTIONS"}
    if relation_kinds and (len(relation_kinds)>30 or any(x not in allowed for x in relation_kinds)):raise ValueError("Неизвестный вид связи.")
    with LOCK:
        m,d,warning=current()
        with index.graph(d/"graph.lbdb",read_only=True) as c:
            start=list(c.execute("MATCH (n:Entity {id:$id}) RETURN n.id,n.title,n.kind,n.path",{"id":entity_id}))
            if not start:raise ValueError("Сущность не найдена.")
            def node(row):
                return {"id":row[0],"title":row[1],"type":row[2],"path":row[3],"url":link(m["commit"],row[3])}
            nodes={entity_id:node(start[0])};front={entity_id};edges={};truncated=False
            for _ in range(depth):
                nxt=set()
                for eid in sorted(front):
                    for direction in ("out","in"):
                        pattern="(a:Entity {id:$id})-[r:Relation]->(b:Entity)" if direction=="out" else "(a:Entity {id:$id})<-[r:Relation]-(b:Entity)"
                        where=" WHERE r.kind IN $kinds" if relation_kinds else ""
                        params={"id":eid}
                        if relation_kinds:params["kinds"]=relation_kinds
                        rows=list(c.execute("MATCH "+pattern+where+" RETURN b.id,b.title,b.kind,b.path,r.kind,r.source_path ORDER BY b.id LIMIT 101",params))
                        if len(rows)>100:truncated=True
                        for row in rows[:100]:
                            nid=row[0]
                            if nid not in nodes:
                                if len(nodes)>=limit+1:truncated=True;continue
                                nodes[nid]=node(row[:4]);nxt.add(nid)
                            a,b=(eid,nid) if direction=="out" else (nid,eid)
                            edges[(a,row[4],b)]={"from_id":a,"kind":row[4],"to_id":b,"source_path":row[5]}
                front=nxt
                if not front:break
            edge_list=list(edges.values())
            if len(edge_list)>300:truncated=True;edge_list=edge_list[:300]
            return {"commit":m["commit"],"nodes":list(nodes.values()),"edges":edge_list,"truncated":truncated,
                    "index_warning":warning,"note":"MENTIONS — только ссылка в тексте, не доказательство участия, причинности или знакомства."}

def lore_index_status()->dict[str,Any]:return status_sync()

async def lore_refresh()->dict[str,Any]:return await asyncio.to_thread(refresh_sync)

async def lore_search(query:str,entity_type:str|None=None,limit:int=15)->dict[str,Any]:
    return await asyncio.to_thread(search_sync,query,entity_type,limit)
async def lore_get(entity_id:str,offset:int=0,max_chars:int=12000)->dict[str,Any]:
    return await asyncio.to_thread(get_sync,entity_id,offset,max_chars)
async def lore_neighbors(entity_id:str,depth:int=1,limit:int=30,relation_kinds:list[str]|None=None)->dict[str,Any]:
    return await asyncio.to_thread(neighbors_sync,entity_id,depth,limit,relation_kinds)
