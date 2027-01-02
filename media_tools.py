"""Private Discord media archive; never writes Discord or approved canon."""
from __future__ import annotations
import asyncio, hashlib, io, json, os, re, secrets, shutil, sqlite3, subprocess, sys, time, zipfile
from contextlib import contextmanager, asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit
from xml.etree import ElementTree as ET
import httpx
from PIL import Image, ImageOps
from mcp.types import CallToolResult, TextContent, ImageContent, EmbeddedResource, BlobResourceContents
import base64
import tempfile
from typing import Any
import discord_reader as reader
from research_db import db as research_db, session

Image.MAX_IMAGE_PIXELS=40_000_000
LOCK=asyncio.Lock()
SCHEMA="""
CREATE TABLE IF NOT EXISTS media(
 guild_id TEXT NOT NULL, attachment_id TEXT NOT NULL, channel_id TEXT NOT NULL, message_id TEXT NOT NULL,
 timestamp TEXT NOT NULL, author_id TEXT, filename TEXT NOT NULL, mime TEXT NOT NULL, declared_size INTEGER,
 width INTEGER,height INTEGER, digest TEXT, actual_size INTEGER, cached_at REAL,
 PRIMARY KEY(guild_id,attachment_id));
CREATE TABLE IF NOT EXISTS memberships(guild_id TEXT, attachment_id TEXT, session_id TEXT,
 PRIMARY KEY(guild_id,attachment_id,session_id));
CREATE TABLE IF NOT EXISTS cursors(guild_id TEXT PRIMARY KEY, last_rowid INTEGER);
CREATE TABLE IF NOT EXISTS extracts(guild_id TEXT,attachment_id TEXT,part INTEGER,text TEXT,method TEXT,
 PRIMARY KEY(guild_id,attachment_id,part));
CREATE TABLE IF NOT EXISTS reviews(id TEXT PRIMARY KEY,guild_id TEXT,attachment_id TEXT,session_id TEXT,
 note TEXT, created REAL);
CREATE TABLE IF NOT EXISTS jobs(guild_id TEXT,attachment_id TEXT,state TEXT DEFAULT 'queued',
 attempts INTEGER DEFAULT 0,due REAL DEFAULT 0,lease REAL DEFAULT 0,error TEXT DEFAULT '',
 PRIMARY KEY(guild_id,attachment_id));
CREATE VIRTUAL TABLE IF NOT EXISTS media_fts USING fts5(filename, body, tokenize='unicode61');
CREATE INDEX IF NOT EXISTS media_dates ON media(guild_id,timestamp,attachment_id);
"""
def root():
    p=Path(os.environ.get("ECLIPSE_MEDIA_DIR","/data/eclipse-chronology/media"))
    p.mkdir(parents=True,exist_ok=True,mode=0o700)
    (p/"objects").mkdir(exist_ok=True,mode=0o700)
    return p

@contextmanager
def db():
    p=root()/"media.sqlite3";fd=os.open(p,os.O_CREAT|os.O_WRONLY,0o600);os.close(fd);p.chmod(0o600)
    c=sqlite3.connect(p,timeout=10);c.row_factory=sqlite3.Row
    try:
        c.executescript(SCHEMA);c.execute("BEGIN IMMEDIATE");yield c;c.commit()
    except BaseException:c.rollback();raise
    finally:c.close()

def _row(c,gid,aid):
    reader.allowed_guild(gid);reader.snowflake(aid)
    row=c.execute("SELECT rowid,* FROM media WHERE guild_id=? AND attachment_id=?",(gid,aid)).fetchone()
    if not row:raise ValueError("Вложение не найдено. Используйте attachment_search или attachment_register.")
    return dict(row)

def _fts(c,gid,aid):
    r=_row(c,gid,aid)
    body="\n".join(x[0] for x in c.execute("SELECT text FROM extracts WHERE guild_id=? AND attachment_id=? ORDER BY part",(gid,aid)))
    c.execute("INSERT OR REPLACE INTO media_fts(rowid,filename,body) VALUES(?,?,?)",(r["rowid"],r["filename"],body))

def _register(c,gid,m,sid=None):
    if m.get("guild_id")!=gid:return 0
    cid=reader.snowflake(m["channel_id"]);mid=reader.snowflake(m["id"]);added=0
    for a in m.get("attachments",[]):
        try:aid=reader.snowflake(a["id"])
        except (ValueError,KeyError,TypeError):continue
        if not isinstance(a.get("filename"),str):continue
        vals=(gid,aid,cid,mid,m["timestamp"],(m.get("author") or {}).get("id"),a["filename"][:512],str(a.get("content_type") or "application/octet-stream")[:128],a.get("size"),a.get("width"),a.get("height"))
        n=c.execute("""INSERT OR IGNORE INTO media(guild_id,attachment_id,channel_id,message_id,timestamp,author_id,filename,mime,declared_size,width,height)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?)""",vals).rowcount
        # A copied attachment ID must never silently acquire a different origin.
        r=_row(c,gid,aid)
        if r["channel_id"]!=cid or r["message_id"]!=mid:continue
        if n:_fts(c,gid,aid);added+=1
        if sid:c.execute("INSERT OR IGNORE INTO memberships VALUES(?,?,?)",(gid,aid,sid))
    return added

def attachment_index_step(guild_id:str,limit:int=1000)->dict[str,Any]:
    gid=reader.allowed_guild(guild_id);reader.bounded(limit,1,5000)
    with db() as c:
        old=c.execute("SELECT last_rowid FROM cursors WHERE guild_id=?",(gid,)).fetchone()
        cursor=old[0] if old else 0
        with research_db() as rc:
            rows=rc.execute("""SELECT r.rowid,r.session_id,r.snapshot_json FROM research_messages r
                JOIN research_sessions s USING(session_id) WHERE s.guild_id=? AND r.rowid>? ORDER BY r.rowid LIMIT ?""",(gid,cursor,limit)).fetchall()
            remaining=rc.execute("""SELECT count(*) FROM research_messages r JOIN research_sessions s USING(session_id)
                WHERE s.guild_id=? AND r.rowid>?""",(gid,rows[-1]["rowid"] if rows else cursor)).fetchone()[0]
        added=sum(_register(c,gid,json.loads(r["snapshot_json"]),r["session_id"]) for r in rows)
        if rows:c.execute("INSERT OR REPLACE INTO cursors VALUES(?,?)",(gid,rows[-1]["rowid"]))
        return {"guild_id":gid,"scanned":len(rows),"added":added,"remaining_snapshots":remaining,
                "total":c.execute("SELECT count(*) FROM media WHERE guild_id=?",(gid,)).fetchone()[0]}

async def attachment_register(guild_id:str,channel_id:str,message_id:str)->dict[str,Any]:
    gid=reader.allowed_guild(guild_id)
    m=await reader.get_message(link=f"https://discord.com/channels/{gid}/{reader.snowflake(channel_id)}/{reader.snowflake(message_id)}")
    if m.get("guild_id")!=gid or m["channel_id"]!=channel_id or m["id"]!=message_id:raise PermissionError("Несовпадение источника")
    with db() as c:
        n=_register(c,gid,m)
        rows=c.execute("SELECT rowid,* FROM media WHERE guild_id=? AND message_id=? AND channel_id=?",(gid,message_id,channel_id))
        return {"added":n,"items":[_public(dict(r)) for r in rows]}

def _object(digest):
    if not re.fullmatch(r"[a-f0-9]{64}",digest or ""):raise ValueError("Некорректный хэш")
    return root()/"objects"/digest

def _public(r):
    r=dict(r);r.pop("rowid",None)
    r["source_url"]=f"https://discord.com/channels/{r['guild_id']}/{r['channel_id']}/{r['message_id']}"
    r["state"]="cached" if r.get("digest") and _object(r["digest"]).is_file() else "metadata"
    return r

def attachment_search(guild_id:str,query:str|None=None,session_id:str|None=None,channel_id:str|None=None,
                      author_id:str|None=None,after_date:str|None=None,before_date:str|None=None,
                      mime_prefix:str|None=None,state:str|None=None,offset:int=0,limit:int=30)->dict[str,Any]:
    gid=reader.allowed_guild(guild_id);reader.bounded(limit,1,100);reader.bounded(offset,0,100000)
    if state not in (None,"cached","metadata"):raise ValueError("state: cached/metadata")
    idx=attachment_index_step(gid,5000)
    cond=["m.guild_id=?"];args=[gid]
    if session_id:
        with research_db() as rc:
            if session(rc,session_id)["guild_id"]!=gid:raise PermissionError("Досье другого сервера")
        cond.append("EXISTS(SELECT 1 FROM memberships x WHERE x.guild_id=m.guild_id AND x.attachment_id=m.attachment_id AND x.session_id=?)");args.append(session_id)
    for col,val in (("channel_id",channel_id),("author_id",author_id)):
        if val:cond.append(f"m.{col}=?");args.append(reader.snowflake(val))
    for op,val in ((">=",after_date),("<",before_date)):
        if val:
            from datetime import datetime,timezone
            dt=datetime.fromisoformat(val.replace("Z","+00:00"))
            if dt.tzinfo is None:dt=dt.replace(tzinfo=timezone.utc)
            cond.append(f"julianday(m.timestamp){op}julianday(?)");args.append(dt.isoformat())
    if mime_prefix:cond.append("substr(m.mime,1,length(?))=?");args.extend([mime_prefix,mime_prefix])
    if state:cond.append("m.digest IS "+("NOT NULL" if state=="cached" else "NULL"))
    if query:
        terms=re.findall(r"[^\W_]+",query,flags=re.UNICODE)[:20]
        if not terms:raise ValueError("Запрос должен содержать слова")
        cond.append("m.rowid IN (SELECT rowid FROM media_fts WHERE media_fts MATCH ?)");args.append(" AND ".join('"'+x+'"' for x in terms))
    where=" AND ".join(cond)
    with db() as c:
        total=c.execute("SELECT count(*) FROM media m WHERE "+where,args).fetchone()[0]
        rows=c.execute("SELECT m.rowid,m.* FROM media m WHERE "+where+" ORDER BY timestamp,attachment_id LIMIT ? OFFSET ?",(*args,limit,offset)).fetchall()
        items=[_public(dict(r)) for r in rows]
    return {"items":items,"total":total,"next_offset":offset+limit if offset+limit<total else None,"index":idx,
            "note":"Поиск по сохранённым вложениям и уже извлечённому тексту. Не доказывает отсутствия в невыкачанных источниках."}

def attachment_info(guild_id:str,attachment_id:str)->dict[str,Any]:
    with db() as c:
        r=_public(_row(c,guild_id,attachment_id))
        r["sessions"]=[v[0] for v in c.execute("SELECT session_id FROM memberships WHERE guild_id=? AND attachment_id=?",(guild_id,attachment_id))]
        r["extractions"]=[dict(v) for v in c.execute("SELECT part,method,length(text) AS chars FROM extracts WHERE guild_id=? AND attachment_id=?",(guild_id,attachment_id))]
        r["reviews"]=[dict(v) for v in c.execute("SELECT id,session_id,note,created FROM reviews WHERE guild_id=? AND attachment_id=? ORDER BY created DESC LIMIT 20",(guild_id,attachment_id))]
        job=c.execute("SELECT state,attempts,error FROM jobs WHERE guild_id=? AND attachment_id=?",(guild_id,attachment_id)).fetchone()
        r["job"]=dict(job) if job else None
        return r

def valid_cdn(url,cid,aid):
    try:
        p=urlsplit(url)
        return (p.scheme=="https" and p.netloc in {"cdn.discordapp.com","media.discordapp.net"} and
                p.path.startswith(f"/attachments/{cid}/{aid}/") and not p.fragment)
    except (ValueError,TypeError):return False

def budget():
    max_file=int(os.environ.get("ECLIPSE_MEDIA_MAX_FILE_MB","32"))*1024**2
    quota=int(os.environ.get("ECLIPSE_MEDIA_QUOTA_MB","2048"))*1024**2
    reserve=int(os.environ.get("ECLIPSE_MEDIA_MIN_FREE_MB","512"))*1024**2
    if max_file<1 or quota<1 or reserve<0:raise ValueError("Некорректные лимиты медиа")
    used=sum(p.stat().st_size for p in (root()/"objects").iterdir() if p.is_file())
    return min(max_file,max(0,quota-used),max(0,shutil.disk_usage(root()).free-reserve))

class CDNUnavailable(RuntimeError):pass

async def download_bytes(url,limit):
    # URL is from a freshly authorized Discord attachment, validated by caller.
    # No Discord authorization header, no redirects.
    async with httpx.AsyncClient(timeout=httpx.Timeout(30),follow_redirects=False,trust_env=False) as http:
        async with http.stream("GET",url,headers={"Accept-Encoding":"identity"}) as res:
            if res.status_code!=200:raise CDNUnavailable(f"Discord CDN HTTP {res.status_code}")
            length=res.headers.get("content-length")
            if length and int(length)>limit:raise ValueError("Файл превышает лимит кэша")
            out=bytearray()
            async for chunk in res.aiter_bytes():
                if len(out)+len(chunk)>limit:raise ValueError("Файл превышает лимит кэша")
                out.extend(chunk)
            return bytes(out)

async def ensure_original(gid,aid):
    async with LOCK:
        with db() as c:r=_row(c,gid,aid)
        if r["digest"] and _object(r["digest"]).is_file():return _object(r["digest"]),r
        cap=budget()
        if cap<=0 or (r["declared_size"] is not None and r["declared_size"]>cap):raise ValueError("Лимит файла/кэша или свободного диска")
        msg=await reader.get_message(link=f"https://discord.com/channels/{gid}/{r['channel_id']}/{r['message_id']}")
        if (msg.get("guild_id"),msg.get("channel_id"),msg.get("id"))!=(gid,r["channel_id"],r["message_id"]):raise PermissionError("Несовпадение источника")
        a=next((x for x in msg.get("attachments",[]) if x.get("id")==aid),None)
        if not a:raise ValueError("Вложение больше недоступно в исходном сообщении")
        url=a.get("url")
        if not valid_cdn(url,r["channel_id"],aid):raise ValueError("Недопустимый Discord CDN URL")
        try:data=await asyncio.wait_for(download_bytes(url,cap),timeout=90)
        except (httpx.RequestError,TimeoutError):raise CDNUnavailable("Discord CDN temporarily unavailable") from None
        if not data or len(data)>cap:raise ValueError("Пустой или слишком большой файл")
        # A proxy-transcoded image is not the original. Require actual bytes to match declared size.
        if a.get("size") is not None and int(a["size"])!=len(data):raise ValueError("Размер оригинала не совпал; файл не сохранён")
        digest=hashlib.sha256(data).hexdigest();p=_object(digest)
        if not p.exists():
            tmp=p.with_name("tmp-"+secrets.token_hex(16))
            try:
                with open(tmp,"xb") as f:os.chmod(tmp,0o600);f.write(data)
                os.replace(tmp,p)
            finally:tmp.unlink(missing_ok=True)
        with db() as c:
            c.execute("UPDATE media SET digest=?,actual_size=?,cached_at=? WHERE guild_id=? AND attachment_id=?",(digest,len(data),time.time(),gid,aid))
            r=_row(c,gid,aid)
        return p,r

def _open_image(p,r,page=None):
    if r["mime"]=="application/pdf" or r["filename"].lower().endswith(".pdf"):
        import pypdfium2 as pdfium
        doc=pdfium.PdfDocument(str(p))
        try:
            page=page or 1
            if not 1<=page<=len(doc):raise ValueError("Страница вне диапазона")
            pg=doc[page-1]
            try:
                w,h=pg.get_size();scale=min(2.5,3000/max(w,h))
                bmp=pg.render(scale=scale)
                try:return bmp.to_pil().copy()
                finally:bmp.close()
            finally:pg.close()
        finally:doc.close()
    with Image.open(p) as im:
        if im.width*im.height>40_000_000:raise ValueError("Слишком большое изображение")
        if page is not None and page!=1:im.seek(page-1)
        return ImageOps.exif_transpose(im).copy()

def _render_inner(p,r,page,crop,max_side):
    im=_open_image(p,r,page)
    size=im.size
    if crop is not None:
        if len(crop)!=4 or not (0<=crop[0]<crop[2]<=size[0] and 0<=crop[1]<crop[3]<=size[1]):raise ValueError("crop: [left,top,right,bottom] в пикселях исходного изображения")
        im=im.crop(tuple(crop))
    im.thumbnail((max_side,max_side),Image.Resampling.LANCZOS)
    if im.mode not in ("RGB","RGBA"):im=im.convert("RGBA")
    b=io.BytesIO();im.save(b,"PNG");fmt="image/png"
    if b.tell()>1_500_000:
        bg=Image.new("RGB",im.size,"white")
        if im.mode=="RGBA":bg.paste(im,mask=im.getchannel("A"))
        else:bg.paste(im)
        b=io.BytesIO();bg.save(b,"JPEG",quality=88);fmt="image/jpeg"
        while b.tell()>1_500_000:
            bg.thumbnail((max(256,int(bg.width*.75)),max(256,int(bg.height*.75))))
            b=io.BytesIO();bg.save(b,"JPEG",quality=82)
        im=bg
    return b.getvalue(),fmt,size,im.size

async def attachment_view(guild_id:str,attachment_id:str,page:int|None=None,crop:list[int]|None=None,max_side:int=1280)->CallToolResult:
    reader.bounded(max_side,256,2048)
    if page is not None:reader.bounded(page,1,500)
    proxy_preview=False
    try:
        p,r=await ensure_original(guild_id,attachment_id)
        data,fmt,size,shown=await asyncio.to_thread(_render,p,r,page,crop,max_side)
    except CDNUnavailable:
        # Discord sometimes exposes a media proxy even when the exact original
        # cannot be fetched. Return a labeled preview; never claim it is the original.
        with db() as c:r=_row(c,guild_id,attachment_id)
        if not r["mime"].startswith("image/"):raise
        cap=min(budget(),8*1024**2)
        if cap<=0:raise ValueError("Нет места для превью")
        msg=await reader.get_message(link=f"https://discord.com/channels/{guild_id}/{r['channel_id']}/{r['message_id']}")
        if (msg.get("guild_id"),msg.get("channel_id"),msg.get("id"))!=(guild_id,r["channel_id"],r["message_id"]):raise PermissionError("Несовпадение источника")
        a=next((x for x in msg.get("attachments",[]) if x.get("id")==attachment_id),None)
        url=(a or {}).get("proxy_url")
        if not valid_cdn(url,r["channel_id"],attachment_id) or urlsplit(url).netloc!="media.discordapp.net":raise
        try:raw=await asyncio.wait_for(download_bytes(url,cap),timeout=45)
        except (httpx.RequestError,TimeoutError):raise CDNUnavailable("Discord media proxy unavailable") from None
        if not raw or len(raw)>cap:raise ValueError("Превью слишком велико")
        with tempfile.TemporaryDirectory(dir=root()) as td:
            p=Path(td)/"preview";p.write_bytes(raw)
            data,fmt,size,shown=await asyncio.to_thread(_render,p,r,page,crop,max_side)
        proxy_preview=True
    meta={**_public(r),"original_view_pixels":size,"returned_pixels":shown,"page":page,"crop":crop,"format":fmt,"proxy_preview":proxy_preview,
          "note":("Только визуальное превью Discord proxy, оригинал не скачан. Координаты относятся к превью." if proxy_preview else "Изображение передано отдельным MCP ImageContent; если клиент его не отображает модели, используйте OCR/ручное чтение. Оригинал сохранён без изменения.")}
    return CallToolResult(content=[TextContent(type="text",text=json.dumps(meta,ensure_ascii=False)),
        ImageContent(type="image",data=base64.b64encode(data).decode("ascii"),mimeType=fmt)])

async def attachment_original(guild_id:str,attachment_id:str)->CallToolResult:
    p,r=await ensure_original(guild_id,attachment_id)
    meta=_public(r)
    if p.stat().st_size>2*1024**2:
        meta["note"]="Оригинал сохранён на сервере. Передача целиком через MCP ограничена 2 MiB; для изображений используйте attachment_view."
        return CallToolResult(content=[TextContent(type="text",text=json.dumps(meta,ensure_ascii=False))])
    data=p.read_bytes()
    if hashlib.sha256(data).hexdigest()!=r["digest"]:raise ValueError("Контрольная сумма кэша не совпала")
    resource=BlobResourceContents(uri=f"eclipse-media://{guild_id}/{attachment_id}",mimeType=r["mime"],blob=base64.b64encode(data).decode("ascii"))
    return CallToolResult(content=[TextContent(type="text",text=json.dumps(meta,ensure_ascii=False)),EmbeddedResource(type="resource",resource=resource)])

def _extract_inner(p,r,page,ocr):
    name=r["filename"].lower()
    if name.endswith((".txt",".md",".csv",".json",".log",".xml",".rtf")) or r["mime"].startswith("text/"):
        if page!=1:raise ValueError("Текстовый файл не имеет страниц")
        if p.stat().st_size>4_000_000:raise ValueError("Текстовый документ больше 4 МБ")
        data=p.read_bytes()
        if len(data)>4_000_000:raise ValueError("Текстовый документ больше 4 МБ")
        try:text=data.decode("utf-8-sig")
        except UnicodeDecodeError:text=data.decode("cp1251",errors="replace")
        return text,"text"
    if name.endswith(".docx"):
        if page!=1:raise ValueError("DOCX извлекается целиком")
        with zipfile.ZipFile(p) as z:
            info=z.getinfo("word/document.xml")
            if info.file_size>8_000_000:raise ValueError("DOCX XML слишком велик")
            data=z.read(info)
        if b"<!DOCTYPE" in data.upper() or b"<!ENTITY" in data.upper():raise ValueError("Небезопасный XML")
        tree=ET.fromstring(data)
        ns="{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
        return "\n".join("".join(t.text or "" for t in el.iter(ns+"t")) for el in tree.iter(ns+"p")),"docx"
    if name.endswith(".pdf") or r["mime"]=="application/pdf":
        if not ocr:
            from pypdf import PdfReader
            doc=PdfReader(str(p))
            if not 1<=page<=len(doc.pages):raise ValueError("Страница вне диапазона")
            text=doc.pages[page-1].extract_text() or ""
            if text.strip():return text,"pdf-text"
        method="pdf-ocr"
    elif r["mime"].startswith("image/") or name.endswith((".png",".jpg",".jpeg",".webp",".gif",".bmp",".tiff")):method="ocr"
    else:raise ValueError("Формат сохранён, но извлечение текста не поддерживается")
    im=_open_image(p,r,page)
    im.thumbnail((3000,3000));b=io.BytesIO();im.convert("RGB").save(b,"PNG")
    try:
        result=subprocess.run(["tesseract","stdin","stdout","-l","rus+eng"],input=b.getvalue(),stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=45,check=True)
    except (subprocess.SubprocessError,FileNotFoundError):raise ValueError("OCR недоступен или превысил лимит времени") from None
    return result.stdout.decode("utf-8",errors="replace"),method

async def attachment_extract(guild_id:str,attachment_id:str,page:int=1,ocr:bool=False,offset:int=0,max_chars:int=12000)->dict[str,Any]:
    reader.bounded(page,1,500);reader.bounded(max_chars,1000,24000);reader.bounded(offset,0,500000)
    p,r=await ensure_original(guild_id,attachment_id)
    with db() as c:
        existing=c.execute("SELECT text,method FROM extracts WHERE guild_id=? AND attachment_id=? AND part=?",(guild_id,attachment_id,page)).fetchone()
    if existing and not ocr:text,method=existing
    else:
        text,method=await asyncio.to_thread(_extract,p,r,page,ocr)
        text=text[:500000]
        with db() as c:
            c.execute("INSERT OR REPLACE INTO extracts VALUES(?,?,?,?,?)",(guild_id,attachment_id,page,text,method))
            _fts(c,guild_id,attachment_id)
    return {"attachment_id":attachment_id,"source_url":_public(r)["source_url"],"page":page,"method":method,
            "text":text[offset:offset+max_chars],"total_chars":len(text),"next_offset":offset+max_chars if offset+max_chars<len(text) else None,
            "note":"Автоматическое извлечение может содержать ошибки; проверяйте визуально."}

def _ahash_inner(p,r):
    im=_open_image(p,r).convert("L").resize((16,16));pixels=list(im.getdata());avg=sum(pixels)/len(pixels)
    return [v>=avg for v in pixels]

async def attachment_compare(guild_id:str,first_id:str,second_id:str)->dict[str,Any]:
    a,ra=await ensure_original(guild_id,first_id);b,rb=await ensure_original(guild_id,second_id)
    identical=ra["digest"]==rb["digest"];similar=None
    if identical:similar=1.0
    elif ra["mime"].startswith("image/") and rb["mime"].startswith("image/"):
        x,y=await asyncio.gather(asyncio.to_thread(_ahash,a,ra),asyncio.to_thread(_ahash,b,rb))
        similar=round(sum(i==j for i,j in zip(x,y))/len(x),3)
    return {"first":_public(ra),"second":_public(rb),"identical_bytes":identical,"visual_hash_similarity":similar,
            "note":"Грубый визуальный хэш для отбора кандидатов, не доказательство одинаковых карт или контроля территории."}

def attachment_review(guild_id:str,attachment_id:str,session_id:str,note:str)->dict[str,Any]:
    if not 1<=len(note.strip())<=8000:raise ValueError("Наблюдение: 1–8000 символов")
    with research_db() as rc:
        if session(rc,session_id)["guild_id"]!=reader.allowed_guild(guild_id):raise PermissionError("Досье другого сервера")
    ident=secrets.token_hex(16)
    with db() as c:
        r=_public(_row(c,guild_id,attachment_id))
        c.execute("INSERT INTO reviews VALUES(?,?,?,?,?,?)",(ident,guild_id,attachment_id,session_id,note,time.time()))
    return {"id":ident,"attachment_id":attachment_id,"source_url":r["source_url"],"status":"draft"}

def attachment_collect(guild_id:str,attachment_ids:list[str],retry_failed:bool=False)->dict[str,Any]:
    reader.allowed_guild(guild_id)
    if not 1<=len(attachment_ids)<=200:raise ValueError("Выберите 1–200 вложений")
    n=0
    with db() as c:
        for aid in dict.fromkeys(attachment_ids):
            r=_public(_row(c,guild_id,aid))
            if r["state"]=="cached":continue
            n+=c.execute("INSERT OR IGNORE INTO jobs(guild_id,attachment_id) VALUES(?,?)",(guild_id,aid)).rowcount
            if retry_failed:n+=c.execute("UPDATE jobs SET state='queued',attempts=0,due=0,lease=0,error='' WHERE guild_id=? AND attachment_id=? AND state='failed'",(guild_id,aid)).rowcount
    return {"queued":n,"note":"Скачиваются только явно выбранные вложения; оригиналы сохраняются без изменения."}

def attachment_queue_status(guild_id:str,offset:int=0,limit:int=50)->dict[str,Any]:
    reader.allowed_guild(guild_id);reader.bounded(limit,1,100);reader.bounded(offset,0,100000)
    with db() as c:
        total=c.execute("SELECT count(*) FROM jobs WHERE guild_id=?",(guild_id,)).fetchone()[0]
        items=[dict(r) for r in c.execute("SELECT j.*,m.filename FROM jobs j JOIN media m USING(guild_id,attachment_id) WHERE j.guild_id=? ORDER BY j.attachment_id LIMIT ? OFFSET ?",(guild_id,limit,offset))]
    return {"total":total,"items":items,"next_offset":offset+limit if offset+limit<total else None,"available_bytes_for_next_file":budget()}

async def worker_once()->bool:
    allowed=reader.configured_guilds()
    if not allowed:return False
    now=time.time();ph=",".join("?" for _ in allowed)
    with db() as c:
        job=c.execute(f"""SELECT * FROM jobs WHERE guild_id IN ({ph}) AND
            ((state='queued' AND due<=?) OR (state='running' AND lease<=?)) ORDER BY due,attachment_id LIMIT 1""",(*allowed,now,now)).fetchone()
        if not job:return False
        j=dict(job)
        c.execute("UPDATE jobs SET state='running',lease=? WHERE guild_id=? AND attachment_id=?",(now+180,j["guild_id"],j["attachment_id"]))
    state="complete";err="";attempt=j["attempts"];due=0
    try:await asyncio.wait_for(ensure_original(j["guild_id"],j["attachment_id"]),timeout=120)
    except asyncio.CancelledError:
        with db() as c:c.execute("UPDATE jobs SET state='queued',lease=0 WHERE guild_id=? AND attachment_id=?",(j["guild_id"],j["attachment_id"]))
        raise
    except Exception as exc:
        attempt+=1;err=type(exc).__name__;state="failed" if attempt>=4 or isinstance(exc,(ValueError,PermissionError)) else "queued";due=time.time()+min(120,5*2**attempt)
    with db() as c:c.execute("UPDATE jobs SET state=?,attempts=?,due=?,lease=0,error=? WHERE guild_id=? AND attachment_id=?",(state,attempt,due,err,j["guild_id"],j["attachment_id"]))
    return True

async def loop():
    import logging
    while True:
        try:
            n=sum(attachment_index_step(g,1000)["scanned"] for g in reader.configured_guilds())
            worked=await worker_once();await asyncio.sleep(.2 if n or worked else 3)
        except asyncio.CancelledError:raise
        except Exception as exc:
            logging.getLogger(__name__).warning("Media worker: %s",type(exc).__name__);await asyncio.sleep(5)

def attach_worker(app):
    old=app.router.lifespan_context
    @asynccontextmanager
    async def lifespan(app):
        async with old(app) as state:
            task=asyncio.create_task(loop())
            try:yield state
            finally:
                task.cancel()
                try:await task
                except asyncio.CancelledError:pass
    app.router.lifespan_context=lifespan
    return app

def _decode_child(op,p,r,*args):
    payload=json.dumps([op,str(p),r,*args],ensure_ascii=False).encode()
    env={k:v for k,v in os.environ.items() if k in {"PATH","LANG","LC_ALL","TESSDATA_PREFIX","LD_LIBRARY_PATH"}}
    try:
        job=subprocess.run([sys.executable,str(Path(__file__).resolve()),"--decode"],input=payload,
            stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=60,env=env,check=True)
        return json.loads(job.stdout)
    except (subprocess.SubprocessError,json.JSONDecodeError):
        raise ValueError("Обработка файла не удалась или превышен лимит ресурсов") from None

def _render(p,r,page,crop,max_side):
    data,fmt,size,shown=_decode_child("render",p,r,page,crop,max_side)
    return base64.b64decode(data),fmt,tuple(size),tuple(shown)

def _extract(p,r,page,ocr):
    return tuple(_decode_child("extract",p,r,page,ocr))

def _ahash(p,r):
    return _decode_child("ahash",p,r)

if __name__=="__main__" and sys.argv[1:]==["--decode"]:
    import resource
    # Bound CPU and address space of decoders; never execute document macros.
    resource.setrlimit(resource.RLIMIT_AS,(768*1024**2,768*1024**2))
    resource.setrlimit(resource.RLIMIT_CPU,(50,50))
    op,p,r,*args=json.load(sys.stdin)
    p=Path(p)
    if op=="render":
        raw,fmt,size,shown=_render_inner(p,r,*args);result=[base64.b64encode(raw).decode(),fmt,size,shown]
    elif op=="extract":
        text,method=_extract_inner(p,r,*args);result=[text[:500000],method]
    elif op=="ahash":result=_ahash_inner(p,r)
    else:raise ValueError("Unknown decoder action")
    json.dump(result,sys.stdout,ensure_ascii=False)
