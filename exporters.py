"""
Сборка выходного документа из строк БД (после правок в таблице-логе).

Форматы:
  - txt       — «[дата] (Имя): текст», заголовки-разделители по каналам;
  - obsidian  — то же + YAML-frontmatter, `## #канал`, имена как [[вики-ссылки]],
                и блок «Персонажи» со списком ссылок;
  - story     — чистое повествование: без отметок времени, сцены как заголовки,
                действия курсивом, реплики — «**Имя.** текст», OOC отброшен;
  - script    — сценарий (Fountain): имя говорящего отдельной строкой, действия
                ремарками; открывается сценарными редакторами и читается глазами;
  - html      — самодостаточная страница: покраска по ролям, оглавление сцен,
                живой поиск. Один файл, никаких внешних ресурсов;
  - dossier   — досье персонажей: сводка по каждому и все его реплики подряд;
  - csv       — колонки chat_id, chat_name, ts, author, content, role…;
  - json      — массив объектов сообщений.

Строки идут в порядке повествования (`seq`), скрытые из экспорта исключены
вызывающим — как и строки за пределами выбранных сцен. Сообщение с непустым
`scene_title` открывает новую сцену: заголовок печатается перед ним.

Дата-время в БД хранится в UTC; здесь переводится в cfg.timezone и формат cfg.
"""

from __future__ import annotations

import csv
import html as html_mod
import io
import json
import re
from datetime import datetime

import core
import narrative

# Соответствие формата расширению и MIME-типу.
FORMATS = {
    "txt": (".txt", "text/plain; charset=utf-8"),
    "obsidian": (".md", "text/markdown; charset=utf-8"),
    "story": (".md", "text/markdown; charset=utf-8"),
    "script": (".fountain", "text/plain; charset=utf-8"),
    "html": (".html", "text/html; charset=utf-8"),
    "dossier": (".md", "text/markdown; charset=utf-8"),
    "csv": (".csv", "text/csv; charset=utf-8"),
    "json": (".json", "application/json; charset=utf-8"),
}


def _by_chat(rows: list[dict]):
    """Группирует строки по каналу, сохраняя порядок (rows уже отсортированы)."""
    groups: list[tuple[str, list[dict]]] = []
    for row in rows:
        name = row.get("chat_name") or row.get("chat_id") or ""
        if not groups or groups[-1][0] != name:
            groups.append((name, []))
        groups[-1][1].append(row)
    return groups


def _dt(row: dict) -> datetime:
    return datetime.fromisoformat(row["ts"])


def _scene(row: dict) -> str:
    return (row.get("scene_title") or "").strip()


def _text_document(rows: list[dict], cfg: core.ScrapeConfig, *,
                   obsidian: bool, run: dict | None) -> str:
    cfg.output_format = "obsidian" if obsidian else "txt"
    out = io.StringIO()
    characters: set[str] = set()

    if obsidian:
        chans = ", ".join(f'"{c.get("name", c.get("id"))}"'
                          for c in (run or {}).get("channels", []))
        out.write(
            "---\n"
            f"scraped: {datetime.now().isoformat(timespec='seconds')}\n"
            "source: discord\n"
            f"channels: [{chans}]\n"
            "tags: [rp-scrape]\n"
            "---\n\n"
        )

    for chat_name, group in _by_chat(rows):
        out.write(f"\n## #{chat_name}\n\n" if obsidian
                  else f"# ===== {chat_name} =====\n")
        for row in group:
            title = _scene(row)
            if title:
                out.write(f"\n### {title}\n\n" if obsidian
                          else f"\n----- {title} -----\n")
            out.write(core.format_line(row["author"], row["content"], _dt(row), cfg))
            characters.add((row["author"] or "").strip())

    if obsidian and characters:
        out.write("\n## Персонажи\n\n")
        for name in sorted(characters):
            out.write(f"- [[{core._wikilink(name)}]]\n")

    return out.getvalue()


def _title_of(run: dict | None) -> str:
    return ((run or {}).get("title") or "").strip() or "Хроника"


def _narrative_blocks(rows: list[dict], *, keep_ooc: bool = False):
    """
    Строки лога как блоки повествования: смена канала, начало сцены и сами
    реплики с уже разрешённой ролью. Общая основа для story/script/html —
    чтобы «что попадает в текст и в каком виде» решалось в одном месте.
    """
    multi_chat = len({r.get("chat_name") for r in rows}) > 1
    current_chat: str | None = None

    for row in rows:
        role = row.get("role") or narrative.detect_role(row.get("content") or "")
        if role == narrative.ROLE_OOC and not keep_ooc:
            continue

        chat = row.get("chat_name") or ""
        if multi_chat and chat != current_chat:
            current_chat = chat
            yield {"kind": "chat", "text": chat, "row": row}

        if _scene(row):
            yield {"kind": "scene", "text": _scene(row), "row": row}

        text = (row.get("content") or "").strip()
        if not text:
            continue
        if role == narrative.ROLE_ACTION:
            text = narrative.strip_action_marks(text)
        yield {"kind": role, "text": text,
               "author": (row.get("author") or "").strip(), "row": row}


def _story_document(rows: list[dict], cfg: core.ScrapeConfig,
                    run: dict | None) -> str:
    """
    Читаемый текст без служебной шелухи: сцены заголовками, действия курсивом,
    реплики с именем говорящего. Даты не печатаются — они в таблице-логе.
    """
    out = io.StringIO()
    out.write(f"# {_title_of(run)}\n\n")

    last_speaker: str | None = None
    wrote_body = False  # чтобы заголовок сразу после шапки не отбивался пустой строкой

    for block in _narrative_blocks(rows):
        kind, text = block["kind"], block["text"]
        if kind in ("chat", "scene"):
            if wrote_body:
                out.write("\n")
            out.write(f"## #{text}\n\n" if kind == "chat" else f"### {text}\n\n")
            last_speaker = None
            continue

        if kind == narrative.ROLE_ACTION:
            out.write(f"*{text}*\n\n")
            last_speaker = None
        elif kind == narrative.ROLE_NARRATION:
            out.write(f"{text}\n\n")
            last_speaker = None
        else:  # речь: имя не повторяем, если говорит тот же персонаж подряд
            author = block["author"]
            prefix = "" if author == last_speaker else f"**{author}.** "
            out.write(f"{prefix}{text}\n\n")
            last_speaker = author
        wrote_body = True

    return out.getvalue()


def _script_document(rows: list[dict], cfg: core.ScrapeConfig,
                     run: dict | None) -> str:
    """
    Сценарий в разметке Fountain: обычный текст, который понимают сценарные
    редакторы (Highland, Beat, afterwriting…) и который читается как есть.

    Имя говорящего форсируем через `@Имя`, а не заглавными буквами: парсеры
    опознают персонажа по CAPS, а кириллические заглавные распознаются не
    везде. Заголовок сцены — форсированный `.Название` по той же причине.
    """
    out = io.StringIO()
    out.write(f"Title: {_title_of(run)}\n")
    out.write("Credit: собрано discrapp\n")
    out.write(f"Draft date: {datetime.now().strftime('%d.%m.%Y')}\n\n\n")

    for block in _narrative_blocks(rows):
        kind, text = block["kind"], block["text"]
        if kind == "chat":
            out.write(f"# {text}\n\n")
        elif kind == "scene":
            out.write(f".{text}\n\n")
        else:
            # Пустая строка внутри блока оборвала бы элемент Fountain — склеиваем.
            body = re.sub(r"\n\s*\n+", "\n", text)
            if kind == narrative.ROLE_SPEECH:
                out.write(f"@{block['author'] or 'НЕИЗВЕСТНЫЙ'}\n{body}\n\n")
            else:  # действие и нарратив — абзацы-ремарки
                out.write(f"{body}\n\n")

    return out.getvalue()


def _character_stats(rows: list[dict], cfg: core.ScrapeConfig) -> list[dict]:
    """
    Сводка по каждому персонажу в пределах выбранных строк: сколько чего сказал,
    в каких сценах участвовал и все его реплики по порядку.
    """
    people: dict[str, dict] = {}
    scene = ""
    for block in _narrative_blocks(rows):
        if block["kind"] == "scene":
            scene = block["text"]
            continue
        if block["kind"] == "chat":
            continue
        name = block["author"] or "(без имени)"
        person = people.setdefault(name, {
            "author": name, "total": 0, "words": 0, "scenes": [], "lines": [],
            "roles": {r: 0 for r in narrative.ROLES},
            "first": None, "last": None,
        })
        person["total"] += 1
        person["words"] += len(block["text"].split())
        person["roles"][block["kind"]] = person["roles"].get(block["kind"], 0) + 1
        if scene and scene not in person["scenes"]:
            person["scenes"].append(scene)
        person["lines"].append({"scene": scene, "role": block["kind"],
                                "text": block["text"]})
        when = core.format_timestamp(_dt(block["row"]), cfg)
        person["first"] = person["first"] or when
        person["last"] = when
    return sorted(people.values(), key=lambda p: (-p["total"], p["author"]))


def _dossier_document(rows: list[dict], cfg: core.ScrapeConfig,
                      run: dict | None) -> str:
    """Досье: таблица-сводка по персонажам, затем реплики каждого по сценам."""
    people = _character_stats(rows, cfg)
    out = io.StringIO()
    out.write(f"# Досье персонажей — {_title_of(run)}\n\n")
    total_lines = sum(p["total"] for p in people)
    scenes = len({s for p in people for s in p["scenes"]})
    out.write(f"Персонажей: **{len(people)}** · реплик: **{total_lines}** · "
              f"сцен: **{scenes}**\n\n")

    if not people:
        out.write("_Нечего показывать._\n")
        return out.getvalue()

    out.write("| Персонаж | Реплик | Речь | Действий | Слов | Сцен | Первое | Последнее |\n")
    out.write("| --- | ---: | ---: | ---: | ---: | ---: | --- | --- |\n")
    for p in people:
        out.write(f"| {p['author']} | {p['total']} | {p['roles'][narrative.ROLE_SPEECH]} "
                  f"| {p['roles'][narrative.ROLE_ACTION]} | {p['words']} "
                  f"| {len(p['scenes'])} | {p['first'] or ''} | {p['last'] or ''} |\n")

    for p in people:
        out.write(f"\n## {p['author']}\n\n")
        out.write(f"**Реплик:** {p['total']} "
                  f"(речь {p['roles'][narrative.ROLE_SPEECH]} · "
                  f"действий {p['roles'][narrative.ROLE_ACTION]} · "
                  f"нарратив {p['roles'][narrative.ROLE_NARRATION]}) · "
                  f"**слов:** {p['words']}\n\n")
        if p["first"]:
            out.write(f"**Появления:** {p['first']} → {p['last']}\n\n")
        if p["scenes"]:
            out.write("**Сцены:** " + ", ".join(p["scenes"]) + "\n\n")

        scene = None
        for line in p["lines"]:
            if line["scene"] != scene:
                scene = line["scene"]
                out.write(f"\n### {scene or 'Вне сцен'}\n\n")
            body = (f"*{line['text']}*" if line["role"] == narrative.ROLE_ACTION
                    else line["text"])
            out.write(f"- {body}\n")

    return out.getvalue()


# Цвета ролей — те же, что в таблице-логе, чтобы страница читалась привычно.
_ROLE_STYLE = {
    narrative.ROLE_SPEECH: ("speech", "речь"),
    narrative.ROLE_ACTION: ("action", "действие"),
    narrative.ROLE_NARRATION: ("narration", "нарратив"),
    narrative.ROLE_OOC: ("ooc", "OOC"),
}

_HTML_CSS = """
:root {
  --bg: #14161c; --card: #1b1e26; --line: #2a2f3a; --muted: #8b93a7;
  --speech: #e6e9ef; --action: #c9b6f5; --narration: #f2c17d; --ooc: #7f879b;
}
@media (prefers-color-scheme: light) {
  :root {
    --bg: #f6f7f9; --card: #fff; --line: #e2e5ea; --muted: #6a7183;
    --speech: #1b1e26; --action: #6b46c1; --narration: #a35b12; --ooc: #8a91a1;
  }
}
* { box-sizing: border-box; }
body { margin: 0; background: var(--bg); color: var(--speech);
       font: 16px/1.65 Georgia, "Iowan Old Style", serif; }
a { color: inherit; }
.wrap { max-width: 1100px; margin: 0 auto; padding: 24px 16px 64px; }
header h1 { font-size: 28px; margin: 0 0 4px; }
header .meta { color: var(--muted); font-size: 14px;
               font-family: system-ui, sans-serif; }
.layout { display: grid; grid-template-columns: 240px 1fr; gap: 28px;
          align-items: start; margin-top: 24px; }
@media (max-width: 820px) { .layout { grid-template-columns: 1fr; } }
nav { position: sticky; top: 16px; background: var(--card); border: 1px solid var(--line);
      border-radius: 12px; padding: 14px; font: 14px/1.5 system-ui, sans-serif;
      max-height: calc(100vh - 32px); overflow: auto; }
@media (max-width: 820px) { nav { position: static; max-height: none; } }
nav h2 { font-size: 12px; text-transform: uppercase; letter-spacing: .08em;
         color: var(--muted); margin: 12px 0 6px; }
nav h2:first-child { margin-top: 0; }
nav ol, nav ul { list-style: none; margin: 0; padding: 0; }
nav li { margin: 2px 0; }
nav a, nav button { display: block; width: 100%; text-align: left; color: inherit;
      background: none; border: 0; padding: 4px 6px; border-radius: 6px;
      cursor: pointer; font: inherit; text-decoration: none; }
nav a:hover, nav button:hover { background: rgba(127, 135, 155, .18); }
nav button.on { background: rgba(201, 182, 245, .22); }
nav .n { color: var(--muted); float: right; }
#q { width: 100%; padding: 9px 11px; border-radius: 9px; border: 1px solid var(--line);
     background: var(--card); color: inherit; font: 14px system-ui, sans-serif;
     margin-bottom: 18px; }
h2.chat { font-size: 15px; font-family: system-ui, sans-serif; color: var(--muted);
          text-transform: uppercase; letter-spacing: .08em; margin: 32px 0 8px; }
h3.scene { font-size: 22px; margin: 28px 0 12px; padding-bottom: 6px;
           border-bottom: 1px solid var(--line); scroll-margin-top: 16px; }
p { margin: 0 0 12px; padding: 4px 10px; border-radius: 8px; }
p.speech { color: var(--speech); background: rgba(230, 233, 239, .05); }
p.action { color: var(--action); background: rgba(201, 182, 245, .08); font-style: italic; }
p.narration { color: var(--narration); background: rgba(242, 193, 125, .07); }
p.ooc { color: var(--ooc); font-size: 14px; }
.name { font-weight: 700; }
.hidden { display: none; }
.empty { color: var(--muted); font-family: system-ui, sans-serif; }
@media print {
  nav, #q, .no-print { display: none; }
  .layout { display: block; }
  body { background: #fff; color: #000; }
  p.action { color: #333; } p.narration { color: #333; }
}
"""

_HTML_JS = """
const q = document.getElementById('q');
const blocks = [...document.querySelectorAll('[data-text]')];
const empty = document.getElementById('empty');
let who = '';

function apply() {
  const needle = q.value.trim().toLowerCase();
  let shown = 0;
  for (const el of blocks) {
    const okText = !needle || el.dataset.text.includes(needle);
    const okWho = !who || el.dataset.author === who;
    const ok = okText && okWho;
    el.classList.toggle('hidden', !ok);
    if (ok) shown++;
  }
  // Заголовок прячем, если внутри него ничего не осталось. Заголовок канала
  // считает и вложенные сцены, поэтому останавливается только на следующем h2.
  for (const h of document.querySelectorAll('h2.chat, h3.scene')) {
    const stop = h.tagName === 'H2' ? ['H2'] : ['H2', 'H3'];
    let node = h.nextElementSibling, any = false;
    while (node && !stop.includes(node.tagName)) {
      if (node.dataset.text && !node.classList.contains('hidden')) { any = true; break; }
      node = node.nextElementSibling;
    }
    h.classList.toggle('hidden', !any);
  }
  empty.classList.toggle('hidden', shown > 0);
}

q.addEventListener('input', apply);
document.querySelectorAll('[data-who]').forEach((btn) => {
  btn.addEventListener('click', () => {
    who = who === btn.dataset.who ? '' : btn.dataset.who;
    document.querySelectorAll('[data-who]').forEach(
      (b) => b.classList.toggle('on', b.dataset.who === who));
    apply();
  });
});
"""


def _inline_html(text: str) -> str:
    """Экранирует текст и переводит остатки markdown-разметки в теги."""
    safe = html_mod.escape(text)
    safe = re.sub(r"\*\*\*(.+?)\*\*\*", r"<strong><em>\1</em></strong>", safe, flags=re.S)
    safe = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", safe, flags=re.S)
    safe = re.sub(r"(?<!\w)[*_](.+?)[*_](?!\w)", r"<em>\1</em>", safe, flags=re.S)
    return safe.replace("\n", "<br>")


def _html_document(rows: list[dict], cfg: core.ScrapeConfig, run: dict | None) -> str:
    """
    Самодостаточная страница: покраска по ролям, оглавление сцен, фильтр по
    персонажу и живой поиск. Ни одного внешнего запроса — файл можно просто
    переслать, и он откроется в любом браузере.
    """
    title = _title_of(run)
    body = io.StringIO()
    scenes: list[tuple[str, str]] = []   # (якорь, заголовок)
    counts: dict[str, int] = {}
    lines = 0

    for block in _narrative_blocks(rows):
        kind, text = block["kind"], block["text"]
        if kind == "chat":
            body.write(f'<h2 class="chat">#{html_mod.escape(text)}</h2>\n')
            continue
        if kind == "scene":
            anchor = f"scene-{block['row']['id']}"
            scenes.append((anchor, text))
            body.write(f'<h3 class="scene" id="{anchor}">{html_mod.escape(text)}</h3>\n')
            continue

        cls = _ROLE_STYLE.get(kind, _ROLE_STYLE[narrative.ROLE_NARRATION])[0]
        author = block["author"]
        counts[author] = counts.get(author, 0) + 1
        lines += 1
        name = (f'<span class="name">{html_mod.escape(author)}.</span> '
                if kind == narrative.ROLE_SPEECH and author else "")
        body.write(
            f'<p class="{cls}" data-author="{html_mod.escape(author)}" '
            f'data-text="{html_mod.escape(text.lower())}">{name}{_inline_html(text)}</p>\n'
        )

    toc = "".join(
        f'<li><a href="#{a}">{html_mod.escape(t)}</a></li>\n' for a, t in scenes
    )
    people = "".join(
        f'<li><button data-who="{html_mod.escape(name)}">{html_mod.escape(name)}'
        f'<span class="n">{n}</span></button></li>\n'
        for name, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    )
    meta = (f"реплик: {lines} · персонажей: {len(counts)} · сцен: {len(scenes)} · "
            f"собрано {datetime.now().strftime('%d.%m.%Y')}")

    return f"""<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html_mod.escape(title)}</title>
<style>{_HTML_CSS}</style>
</head>
<body>
<div class="wrap">
<header>
  <h1>{html_mod.escape(title)}</h1>
  <div class="meta">{meta}</div>
</header>
<div class="layout">
  <nav class="no-print">
    <h2>Сцены</h2>
    <ol>{toc or '<li class="empty">нет</li>'}</ol>
    <h2>Персонажи</h2>
    <ul>{people or '<li class="empty">нет</li>'}</ul>
  </nav>
  <main>
    <input id="q" type="search" placeholder="Поиск по тексту…" autocomplete="off">
    {body.getvalue()}
    <p id="empty" class="empty hidden">Ничего не найдено.</p>
  </main>
</div>
</div>
<script>{_HTML_JS}</script>
</body>
</html>
"""


def _csv_document(rows: list[dict], cfg: core.ScrapeConfig) -> str:
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["chat_id", "chat_name", "datetime", "author", "message",
                     "role", "scene"])
    for row in rows:
        writer.writerow([
            row["chat_id"], row["chat_name"],
            core.format_timestamp(_dt(row), cfg),
            row["author"], row["content"],
            row.get("role") or "", _scene(row),
        ])
    return out.getvalue()


def _json_document(rows: list[dict], cfg: core.ScrapeConfig) -> str:
    payload = [
        {
            "chat_id": row["chat_id"],
            "chat_name": row["chat_name"],
            "datetime": core.format_timestamp(_dt(row), cfg),
            "author": row["author"],
            "message": row["content"],
            "kind": row["kind"],
            "role": row.get("role") or "",
            "scene": _scene(row),
            "note": row.get("note") or "",
        }
        for row in rows
    ]
    return json.dumps(payload, ensure_ascii=False, indent=2)


def build(fmt: str, rows: list[dict], cfg: core.ScrapeConfig,
          *, run: dict | None = None) -> str:
    """Строит документ выбранного формата из строк БД."""
    if fmt == "csv":
        return _csv_document(rows, cfg)
    if fmt == "json":
        return _json_document(rows, cfg)
    if fmt == "story":
        return _story_document(rows, cfg, run)
    if fmt == "script":
        return _script_document(rows, cfg, run)
    if fmt == "html":
        return _html_document(rows, cfg, run)
    if fmt == "dossier":
        return _dossier_document(rows, cfg, run)
    return _text_document(rows, cfg, obsidian=(fmt == "obsidian"), run=run)
