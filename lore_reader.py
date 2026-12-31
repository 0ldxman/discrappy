"""Read approved Obsidian Markdown from a pinned Git commit; resolve explicit links."""
from __future__ import annotations
import os,posixpath,re,shlex,subprocess
from datetime import date,datetime
from pathlib import Path
from typing import Any
import yaml

REPO="0ldxman/Eclipse-Protocol-Lore"
CANON="01 - Канон/"
KINDS={"event","story_unit","character","organization","state","technology","document","place","location","other"}
PEOPLE={"character","organization","state"}
PLACES={"place","location","state","other"}
LINKS={
 "story_units":({"story_unit"},True),"parent_unit":({"story_unit"},False),
 "parent_event":({"event"},False),"locations":(PLACES,True),"participants":({"character"},True),
 "organizations":({"organization"},True),"birthplace":(PLACES,False),
 "citizenship":({"state"},True),"affiliations":({"organization"},True),
 "founders":(PEOPLE,True),"headquarters":(PLACES,True),"parent_organization":({"organization"},False),
 "capital":(PLACES,True),"region":(PLACES,False),
 "developers":(PEOPLE,True),"operators":(PEOPLE,True),"authors":(PEOPLE,True),"recipients":(PEOPLE,True),
}
DATES={"world_start","world_end","rp_start","rp_end","birth_date","death_date","founded_date","dissolved_date","developed_date","introduced_date","world_date","rp_date"}
WIKI=re.compile(r"\[\[([^\[\]\n]+)\]\]")
URL=re.compile(r"https?://[^\s<>\[\]\"']+")

class StrictLoader(yaml.SafeLoader):pass
def unique_mapping(loader,node,deep=False):
    mapping={}
    for k,v in node.value:
        key=loader.construct_object(k,deep=deep)
        if not isinstance(key,str) or key in mapping:raise ValueError("Повторяющийся или нестроковый YAML-ключ.")
        mapping[key]=loader.construct_object(v,deep=deep)
    return mapping
StrictLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,unique_mapping)

def run_git(repo:Path,*args:str,env:dict|None=None,timeout:int=60)->bytes:
    try:
        p=subprocess.run(["git","-C",str(repo),"-c","core.hooksPath=/dev/null",*args],
                         stdout=subprocess.PIPE,stderr=subprocess.PIPE,env=env,timeout=timeout,check=True)
    except subprocess.TimeoutExpired:raise RuntimeError("Git: истекло время операции.") from None
    except (OSError,subprocess.CalledProcessError) as e:
        # Never return remote credentials, configured secret paths or raw subprocess environment.
        raise RuntimeError(f"Git: операция {args[0]} не выполнена. Проверьте доступ, ключ и журнал сервера.") from None
    return p.stdout

def git_source(data:Path)->tuple[Path,str]:
    if local:=os.getenv("ECLIPSE_LORE_LOCAL_REPO"):
        p=Path(local)
        return p,run_git(p,"rev-parse","HEAD").decode().strip()
    key=os.getenv("ECLIPSE_LORE_SSH_KEY");hosts=os.getenv("ECLIPSE_LORE_KNOWN_HOSTS")
    if not key or not hosts:raise RuntimeError("Не настроены ECLIPSE_LORE_SSH_KEY / ECLIPSE_LORE_KNOWN_HOSTS.")
    if not Path(key).is_file() or not Path(hosts).is_file():raise RuntimeError("Не найден секрет SSH или known_hosts.")
    repo=data/"git";repo.mkdir(parents=True,exist_ok=True)
    if not (repo/"HEAD").exists():run_git(repo,"init","--bare")
    env=dict(os.environ,GIT_TERMINAL_PROMPT="0",GIT_CONFIG_NOSYSTEM="1",GIT_CONFIG_GLOBAL="/dev/null",
        GIT_ALLOW_PROTOCOL="ssh",GIT_SSH_COMMAND="ssh -o BatchMode=yes -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes -o HostKeyAlgorithms=ssh-ed25519 -o ConnectTimeout=15 -i "+shlex.quote(key)+" -o UserKnownHostsFile="+shlex.quote(hosts))
    run_git(repo,"fetch","--no-tags","--depth=1",f"git@github.com:{REPO}.git","refs/heads/main",env=env,timeout=90)
    return repo,run_git(repo,"rev-parse","FETCH_HEAD").decode().strip()

def git_notes(repo:Path,commit:str|None=None)->tuple[str,dict[str,str]]:
    sha=commit or run_git(repo,"rev-parse","HEAD").decode().strip()
    if not re.fullmatch(r"[a-f0-9]{40,64}",sha):raise ValueError("Некорректный Git commit SHA.")
    rows=run_git(repo,"ls-tree","-r","-z","-l",sha,"--",CANON.rstrip("/")).split(b"\0")
    result={};total=0
    for row in rows:
        if not row:continue
        info,p=row.split(b"\t",1);mode,kind,blob,size=info.decode().split();path=p.decode("utf-8")
        if not path.startswith(CANON) or not path.lower().endswith(".md"):continue
        if mode not in {"100644","100755"} or kind!="blob":raise ValueError("Недопустимый объект вместо заметки: "+path)
        n=int(size);total+=n
        if n>4_000_000 or total>150_000_000 or len(result)>=30000:raise ValueError("Превышен лимит размера канона.")
        result[path]=run_git(repo,"cat-file","blob",blob).decode("utf-8-sig")
    return sha,result

def parse_notes(files:dict[str,str])->dict[str,Any]:
    nodes=[];edges=[];errors=[];warnings=[];seen=set()
    def report(dst,path,code,message):dst.append({"path":path,"code":code,"message":message})
    for path,text in sorted(files.items()):
        if not path.startswith(CANON) or not path.lower().endswith(".md"):continue
        block=re.match(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)",text,re.S)
        if not block:
            report(warnings if path.startswith(CANON+"019 - Другое/") else errors,path,"missing_frontmatter","Нет YAML-свойств; заметка не индексирована.")
            continue
        try:
            props=yaml.load(block.group(1),Loader=StrictLoader)
            if not isinstance(props,dict):raise ValueError("Свойства не являются объектом.")
            for key,v in list(props.items()):
                def atom(x):
                    if isinstance(x,(date,datetime)):return x.isoformat()
                    if x is None or isinstance(x,(str,int,float,bool)):return x
                    raise ValueError("Вложенное свойство не поддерживается.")
                props[key]=[atom(x) for x in v] if isinstance(v,list) else atom(v)
        except (ValueError,yaml.YAMLError,TypeError) as e:
            report(errors,path,"invalid_yaml",str(e)[:200]);continue
        ident,kind,title=props.get("id"),props.get("type"),props.get("title")
        if not isinstance(ident,str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}",ident):
            report(errors,path,"invalid_id","Нужен уникальный постоянный ID.");continue
        if ident in seen:
            report(errors,path,"duplicate_id",ident);continue
        seen.add(ident)
        if not isinstance(kind,str) or kind not in KINDS or not isinstance(title,str) or not title.strip():
            report(errors,path,"invalid_type_title","Неизвестный тип или пустое название.");continue
        aliases=props.get("aliases") or []
        if not isinstance(aliases,list) or any(not isinstance(x,str) for x in aliases):
            report(errors,path,"invalid_aliases","aliases должен быть списком строк.");continue
        for key in DATES:
            val=props.get(key)
            if val is not None and val!="":
                try:
                    if not isinstance(val,str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}",val):raise ValueError()
                    date.fromisoformat(val)
                except ValueError:report(errors,path,"invalid_date",key+" требует YYYY-MM-DD или пустого значения.")
        for a,b in (("rp_start","rp_end"),("world_start","world_end"),("birth_date","death_date"),("founded_date","dissolved_date")):
            x,y=props.get(a),props.get(b)
            if isinstance(x,str) and isinstance(y,str) and x and y and x>y:report(errors,path,"reversed_dates",a+" позже "+b)
        body=text[block.end():].lstrip("\r\n")
        urls=list(dict.fromkeys(u.rstrip(".,;:!?)]}") for u in URL.findall(body)))
        nodes.append({"id":ident,"type":kind,"title":title,"path":path,"aliases":aliases,"properties":props,"text":body,"sources":urls})
    pathmap={}
    for n in nodes:
        key=n["path"][:-3].casefold()
        if key in pathmap:report(errors,n["path"],"ambiguous_path","Коллизия пути без учёта регистра.")
        pathmap[key]=n
    names={}
    for n in nodes:
        for name in {posixpath.basename(n["path"])[:-3],n["title"],*n["aliases"]}:
            names.setdefault(name.casefold(),{})[n["id"]]=n
    def resolve(n,raw):
        target=raw.split("|",1)[0].split("#",1)[0].split("^",1)[0].strip()
        if not target:return None,"empty"
        target=target[:-3] if target.lower().endswith(".md") else target
        if target.startswith("./") or target.startswith("../"):
            target=posixpath.normpath(posixpath.join(posixpath.dirname(n["path"]),target))
        exact=pathmap.get(target.casefold())
        if exact:return exact,None
        if "/" in target:
            # Obsidian also allows a unique path suffix.
            matches=[m for p,m in pathmap.items() if p.endswith("/"+target.casefold())]
        else:matches=list(names.get(target.casefold(),{}).values())
        return (matches[0],None) if len(matches)==1 else (None,"ambiguous" if matches else "unresolved")
    edge_keys=set()
    def edge(n,m,kind):
        if n["id"]==m["id"]:return
        key=(n["id"],kind,m["id"])
        if key not in edge_keys:
            edge_keys.add(key);edges.append({"from_id":key[0],"kind":key[1],"to_id":key[2],"source_path":n["path"]})
    for n in nodes:
        for key,(expected,many) in LINKS.items():
            value=n["properties"].get(key)
            if value is None or value=="" or value==[]:continue
            if (many and not isinstance(value,list)) or (not many and not isinstance(value,str)):
                report(errors,n["path"],"invalid_link_property",key);continue
            for link in value if many else [value]:
                match=WIKI.fullmatch(link) if isinstance(link,str) else None
                if not match:
                    if key=="region" and isinstance(link,str):continue
                    report(errors,n["path"],"invalid_link_property",key+": нужна внутренняя ссылка Obsidian.");continue
                m,err=resolve(n,match.group(1))
                if err:report(errors,n["path"],err+"_link",key+": "+link);continue
                if m["type"] not in expected:report(errors,n["path"],"wrong_link_type",key+": "+m["type"]);continue
                if n["id"]==m["id"]:report(errors,n["path"],"self_link",key);continue
                edge(n,m,key.upper())
        for match in WIKI.finditer(n["text"]):
            m,err=resolve(n,match.group(1))
            if m:edge(n,m,"MENTIONS")
            elif err!="empty" and not re.search(r"\.(png|jpe?g|webp|gif|pdf|svg|mp4|mp3|wav)(?:\||$)",match.group(1),re.I):
                report(warnings,n["path"],err+"_mention",match.group(1)[:200])
    # Explicit hierarchy integrity; unknown dates are never inferred.
    parent={e["from_id"]:e["to_id"] for e in edges if e["kind"] in {"PARENT_UNIT","PARENT_EVENT","PARENT_ORGANIZATION"}}
    by_id={n["id"]:n for n in nodes}
    for n in nodes:
        if n["type"]!="story_unit":continue
        unit=n["properties"].get("unit_type")
        seq=n["properties"].get("sequence")
        if not isinstance(unit,str) or unit not in {"cycle","act","part"}:
            report(errors,n["path"],"invalid_unit_type","unit_type: cycle, act или part.")
            continue
        if not isinstance(seq,int) or isinstance(seq,bool) or seq<1:
            report(errors,n["path"],"invalid_unit_sequence","sequence должен быть положительным целым.")
        target=parent.get(n["id"])
        expected={"cycle":None,"act":"cycle","part":"act"}[unit]
        if (target is not None if expected is None else not target or by_id[target]["properties"].get("unit_type")!=expected):
            report(errors,n["path"],"invalid_unit_parent","Некорректный родитель сюжетной единицы.")
    for child in parent:
        seen_chain=set();cur=child
        while cur in parent:
            if cur in seen_chain:
                report(errors,by_id[child]["path"],"parent_cycle","Циклическая родительская связь.");break
            seen_chain.add(cur);cur=parent[cur]
    return {"nodes":nodes,"edges":edges,"errors":errors,"warnings":warnings}
