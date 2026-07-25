"""
Веб-приложение (FastAPI) для скрэппинга Discord → Nextcloud.

Возможности UI:
  1. список каналов сервера с поиском (вкл. ветки и посты форума);
  2. настройка параметров (ID сервера, токен бота, креды Nextcloud);
  3. запуск скрэппинга по выбранным каналам с доп. опциями;
  4. live-просмотр собираемых реплик (SSE);
  5. выбор папки Nextcloud, куда сохранить файл.

Секреты хранятся на сервере (config_store) и не возвращаются в браузер.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, Response, StreamingResponse

import config_store
import core
import db
import discord_rest
import exporters
import narrative
import nextcloud

BASE_DIR = Path(__file__).parent
# Собранный фронтенд (frontend/dist) — приоритетно; иначе старая статика.
STATIC_DIR = Path(os.getenv("STATIC_DIR") or (BASE_DIR / "frontend" / "dist"))
if not STATIC_DIR.exists():
    STATIC_DIR = BASE_DIR / "static"
INDEX_FILE = STATIC_DIR / "index.html"
OUTPUT_DIR = Path(os.getenv("DATA_DIR", "data")) / "outputs"
# Разрешённые источники для встраивания в iframe (Nextcloud). Напр. https://cloud.example.com
FRAME_ANCESTORS = os.getenv("FRAME_ANCESTORS", "'self'").strip()

app = FastAPI(title="discrapp")


@app.middleware("http")
async def _frame_headers(request: Request, call_next):
    # Разрешаем встраивание в Nextcloud (External Sites) через CSP frame-ancestors.
    resp = await call_next(request)
    resp.headers["Content-Security-Policy"] = f"frame-ancestors {FRAME_ANCESTORS}"
    return resp


# ------------------------------- Задачи скрэппинга ---------------------------

@dataclass
class Job:
    id: str
    queue: "asyncio.Queue[dict | None]" = field(default_factory=asyncio.Queue)
    task: asyncio.Task | None = None
    output_path: Path | None = None

JOBS: dict[str, Job] = {}


def _cfg_from_params(p: dict) -> core.ScrapeConfig:
    return core.ScrapeConfig.build(
        author_ids=p.get("author_ids", ""),
        name_whitelist=p.get("character_names", ""),
        name_blacklist=p.get("name_blacklist", ""),
        text_contains=p.get("text_contains", ""),
        text_masks=p.get("text_masks", ""),
        text_fuzzy=p.get("text_fuzzy", ""),
        fuzzy_threshold=p.get("fuzzy_threshold", ""),
        timezone=p.get("timezone", ""),
        time_format=p.get("time_format", ""),
        output_format=p.get("output_format", ""),
        mode=p.get("mode", ""),
        text_name_patterns=p.get("text_name_patterns", ""),
        text_fallback_nick=p.get("text_fallback_nick"),
        text_ignore_bots=p.get("text_ignore_bots"),
        text_command_prefixes=p.get("text_command_prefixes", ""),
        text_ooc_prefixes=p.get("text_ooc_prefixes", ""),
    )


def _parse_dt(value: str | None, cfg: core.ScrapeConfig) -> datetime | None:
    if not value:
        return None
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=cfg.timezone) if cfg.timezone else dt.astimezone()
    return dt


async def _channel_bounds(token, ch_id, after, before):
    """Границы диапазона ID канала для прогресс-бара + отметка старта времени."""
    t0 = time.monotonic()
    start_id = end_id = 0
    try:
        start_id = (discord_rest.datetime_to_snowflake(after) if after
                    else int(await discord_rest.get_first_message_id(token, ch_id) or 0))
        if before:
            end_id = discord_rest.datetime_to_snowflake(before)
        else:
            ch = await discord_rest.get_channel(token, ch_id)
            end_id = int(ch.get("last_message_id") or 0)
    except Exception:  # noqa: BLE001 — прогресс необязателен, не валим задачу
        pass
    return start_id, end_id, t0


def _progress(cur: int, start: int, end: int, t0: float):
    """(процент, ETA сек) по позиции ID в диапазоне. None если оценить нельзя."""
    if not end or end <= start:
        return (None, None)
    frac = min(max((cur - start) / (end - start), 0.0), 1.0)
    elapsed = time.monotonic() - t0
    eta = round(elapsed * (1 - frac) / frac) if frac > 0.02 else None
    return (round(frac * 100, 1), eta)


async def _run_job(job: Job, params: dict) -> None:
    q = job.queue
    total_lines = 0
    total_seen = 0

    async def emit(event: dict) -> None:
        await q.put(event)

    try:
        stored = config_store.load()
        token = stored.get("discord_token", "").strip()
        if not token:
            raise RuntimeError("Токен бота не задан в настройках.")

        cfg = _cfg_from_params({**stored, **params})
        after = _parse_dt(params.get("after"), cfg)
        before = _parse_dt(params.get("before"), cfg)
        channels: list[dict] = params.get("channels") or []
        if not channels:
            raise RuntimeError("Не выбран ни один канал.")

        obsidian = cfg.output_format == "obsidian"
        ext = ".md" if obsidian else ".txt"
        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        job.output_path = OUTPUT_DIR / f"{job.id}{ext}"
        characters: set[str] = set()
        # Ники упомянутых: Discord отдаёт их в каждом сообщении, а по одному id
        # персонажа не восстановить — игрок может вести нескольких.
        mention_names: dict[str, str] = {}

        # Каждый скрэппинг — «прогон» в БД; строки сохраняем туда (таблица-лог).
        title = ", ".join(c.get("name", str(c["id"])) for c in channels)[:200]
        db.create_run(job.id, guild_id=stored.get("guild_id", ""),
                      channels=channels, params=params, title=title)

        with open(job.output_path, "w", encoding="utf-8") as out:
            if obsidian:
                names = ", ".join(f'"{c.get("name", c["id"])}"' for c in channels)
                out.write(
                    "---\n"
                    f"scraped: {datetime.now().isoformat(timespec='seconds')}\n"
                    f"source: discord\n"
                    f"channels: [{names}]\n"
                    "tags: [rp-scrape]\n"
                    "---\n\n"
                )

            for idx, ch in enumerate(channels):
                ch_id = str(ch["id"])
                ch_name = ch.get("name", ch_id)
                # Оценка диапазона для прогресс-бара (по снежинкам ID).
                start_id, end_id, t0 = await _channel_bounds(
                    token, ch_id, after, before
                )
                await emit({"type": "channel", "name": ch_name, "id": ch_id,
                            "index": idx + 1, "count": len(channels)})
                out.write(f"\n## #{ch_name}\n\n" if obsidian
                          else f"# ===== {ch_name} =====\n")

                seen = 0
                async for msg in discord_rest.iter_messages(
                    token, ch_id, after=after, before=before
                ):
                    seen += 1
                    total_seen += 1
                    author = msg.get("author", {})
                    author_id = int(author.get("id", 0))
                    created = datetime.fromisoformat(msg["timestamp"])
                    for user in msg.get("mentions") or []:
                        nick = user.get("global_name") or user.get("username")
                        if user.get("id") and nick:
                            mention_names[str(user["id"])] = nick

                    sender_id, sender = _sender_of(msg)
                    if sender_id and sender:
                        mention_names.setdefault(sender_id, sender)

                    async def _write(nm, txt, kind):
                        nonlocal total_lines
                        out.write(core.format_line(nm, txt, created, cfg))
                        total_lines += 1
                        characters.add(nm.strip())
                        db.add_message(job.id, chat_id=ch_id, chat_name=ch_name,
                                       created_at=created, author=nm, author_id=author_id,
                                       content=txt, kind=kind, discord_msg_id=msg["id"],
                                       sender=sender, sender_id=sender_id)
                        await emit({"type": "line", "channel": ch_name,
                                    "ts": core.format_timestamp(created, cfg),
                                    "name": nm.strip(), "text": txt.strip()})

                    # эмбеды (фильтр по author_ids — только здесь)
                    if cfg.collect_embeds and not (cfg.author_ids and author_id not in cfg.author_ids):
                        for embed in msg.get("embeds", []):
                            name = (embed.get("author") or {}).get("name") or embed.get("title")
                            desc = embed.get("description")
                            if core.is_character(name, desc, cfg):
                                await _write(name, desc, "embed")

                    # обычный текст от лица персонажа
                    if cfg.collect_text:
                        nm, txt, reason = core.extract_text_reply(
                            msg.get("content"), cfg, author)
                        if reason is None:
                            await _write(nm, txt, "text")

                    if seen % 100 == 0:
                        pct, eta = _progress(int(msg["id"]), start_id, end_id, t0)
                        await emit({"type": "progress", "seen": total_seen,
                                    "lines": total_lines, "percent": pct, "eta": eta,
                                    "channel_index": idx + 1, "count": len(channels)})

            if obsidian and characters:
                out.write("\n## Персонажи\n\n")
                for nm in sorted(characters):
                    out.write(f"- [[{core._wikilink(nm)}]]\n")

        if mention_names:
            db.update_prefs(job.id, {"mentions": mention_names})

        await emit({"type": "progress", "seen": total_seen, "lines": total_lines,
                    "percent": 100.0, "eta": 0})

        if total_lines == 0:
            db.set_run_status(job.id, "done")
            await emit({"type": "done", "lines": 0, "run_id": job.id,
                        "message": "Реплик не найдено."})
            return

        db.set_run_status(job.id, "done")
        upload = params.get("upload", False)
        result: dict = {"type": "done", "lines": total_lines, "run_id": job.id,
                        "characters": len(characters),
                        "download": f"/api/scrape/{job.id}/download"}
        if upload:
            nc = nextcloud.NextcloudConfig.from_mapping(stored)
            ts_tag = datetime.now().strftime("%Y%m%d-%H%M%S")
            filename = params.get("filename", "").strip() or f"scrape-{ts_tag}"
            if not filename.endswith((".txt", ".md")):
                filename += ext
            await emit({"type": "status", "message": "Заливаю на Nextcloud…"})
            remote_path, link = await nextcloud.upload_and_share(
                nc, str(job.output_path), filename,
                remote_dir=params.get("dest_dir"), share=params.get("share", True),
            )
            result["remote_path"] = remote_path
            result["link"] = link
        await emit(result)
    except asyncio.CancelledError:
        # Пользователь нажал «Стоп»: сообщаем о частичном результате и выходим.
        db.set_run_status(job.id, "stopped")
        await q.put({
            "type": "done", "stopped": True, "lines": total_lines, "run_id": job.id,
            "download": f"/api/scrape/{job.id}/download" if total_lines else None,
        })
    except Exception as exc:  # noqa: BLE001 — доносим ошибку в UI
        db.set_run_status(job.id, "error")
        await q.put({"type": "error", "message": str(exc)})
    finally:
        await q.put(None)  # сигнал завершения SSE


# --------------------------------- API ---------------------------------------

@app.get("/api/config")
async def get_config() -> dict:
    return config_store.public_view()


@app.post("/api/config")
async def set_config(payload: dict) -> dict:
    return config_store.save(payload)


@app.get("/api/guilds")
async def guilds() -> list[dict]:
    token = config_store.load().get("discord_token", "").strip()
    if not token:
        raise HTTPException(400, "Токен бота не задан.")
    try:
        return await discord_rest.get_guilds(token)
    except discord_rest.DiscordError as exc:
        raise HTTPException(400, str(exc))


@app.get("/api/channels")
async def channels(guild_id: str = "") -> list[dict]:
    stored = config_store.load()
    token = stored.get("discord_token", "").strip()
    guild_id = guild_id or stored.get("guild_id", "").strip()
    if not token:
        raise HTTPException(400, "Токен бота не задан.")
    if not guild_id:
        raise HTTPException(400, "Не указан ID сервера.")
    try:
        chans = await discord_rest.get_channels(token, guild_id)
    except discord_rest.DiscordError as exc:
        raise HTTPException(400, str(exc))
    return [c.to_dict() for c in chans]


@app.get("/api/folders")
async def folders(path: str = "") -> dict:
    stored = config_store.load()
    try:
        nc = nextcloud.NextcloudConfig.from_mapping(stored)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    try:
        subfolders = await nextcloud.list_folders(nc, path)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, f"Nextcloud: {exc}")
    return {"path": path.strip("/"), "folders": subfolders}


@app.post("/api/preview")
async def preview(payload: dict) -> dict:
    """
    Образец последних сообщений канала с классификацией каждого embed'а
    (взято/отброшено и почему) + структурные признаки (color/thumbnail/fields)
    для подбора фильтров. Использует токен и фильтры из сохранённого конфига,
    переопределяемые полями payload.
    """
    stored = config_store.load()
    token = stored.get("discord_token", "").strip()
    if not token:
        raise HTTPException(400, "Токен бота не задан.")
    channel_id = str(payload.get("channel_id") or "").strip()
    if not channel_id:
        raise HTTPException(400, "Не выбран канал для предпросмотра.")
    limit = int(payload.get("limit", 50) or 50)

    cfg = _cfg_from_params({**stored, **payload})
    try:
        messages = await discord_rest.get_recent_messages(token, channel_id, limit)
    except discord_rest.DiscordError as exc:
        raise HTTPException(400, str(exc))

    items: list[dict] = []
    kept = 0
    dropped: dict[str, int] = {}

    def add(kind, ts, name, text, ok, reason, **extra):
        nonlocal kept
        items.append({"kind": kind, "ts": ts, "name": (name or "").strip(),
                      "text": (text or "").strip()[:280], "kept": ok,
                      "reason": reason, **extra})
        if ok:
            kept += 1
        else:
            dropped[reason] = dropped.get(reason, 0) + 1

    for msg in messages:
        author = msg.get("author", {})
        author_id = int(author.get("id", 0))
        ts = core.format_timestamp(datetime.fromisoformat(msg["timestamp"]), cfg)

        if cfg.collect_embeds:
            for embed in msg.get("embeds", []):
                name = (embed.get("author") or {}).get("name") or embed.get("title")
                desc = embed.get("description")
                if cfg.author_ids and author_id not in cfg.author_ids:
                    ok, reason = False, "другой автор"
                else:
                    ok, reason = core.classify(name, desc, cfg)
                add("embed", ts, name, desc, ok, reason,
                    color=embed.get("color"), has_thumbnail="thumbnail" in embed,
                    has_fields=bool(embed.get("fields")))

        if cfg.collect_text and (msg.get("content") or "").strip():
            nm, txt, reason = core.extract_text_reply(msg.get("content"), cfg, author)
            display = nm if nm else core.text_display_name(author)
            add("text", ts, display, txt or msg.get("content"), reason is None, reason or "ок",
                color=None, has_thumbnail=False, has_fields=False)

    return {"total": len(items), "kept": kept, "dropped": dropped, "items": items}


@app.post("/api/scrape")
async def start_scrape(params: dict) -> dict:
    job = Job(id=uuid.uuid4().hex)
    JOBS[job.id] = job
    job.task = asyncio.create_task(_run_job(job, params))
    return {"job_id": job.id}


@app.post("/api/scrape/{job_id}/stop")
async def stop_scrape(job_id: str) -> dict:
    """Принудительно останавливает задачу скрэппинга (отменяет фоновую корутину)."""
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(404, "Задача не найдена.")
    if job.task and not job.task.done():
        job.task.cancel()
    return {"stopping": True}


@app.get("/api/scrape/{job_id}/events")
async def scrape_events(job_id: str) -> StreamingResponse:
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(404, "Задача не найдена.")

    async def gen():
        try:
            while True:
                try:
                    item = await asyncio.wait_for(job.queue.get(), timeout=15)
                except asyncio.TimeoutError:
                    yield ": ping\n\n"  # keep-alive для прокси
                    continue
                if item is None:
                    yield "event: end\ndata: {}\n\n"
                    break
                yield f"data: {json.dumps(item, ensure_ascii=False)}\n\n"
        finally:
            JOBS.pop(job_id, None)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache",
                                      "X-Accel-Buffering": "no"})


@app.get("/api/scrape/{job_id}/download")
async def download(job_id: str):
    job = JOBS.get(job_id)
    path = job.output_path if job and job.output_path else None
    if not path:  # задача уже удалена из памяти — ищем файл по обоим расширениям
        for ext in (".md", ".txt"):
            cand = OUTPUT_DIR / f"{job_id}{ext}"
            if cand.exists():
                path = cand
                break
    if not path or not Path(path).exists():
        raise HTTPException(404, "Файл не найден (возможно, задача ещё идёт).")
    return FileResponse(path, filename=f"scrape-{job_id}{Path(path).suffix}",
                        media_type="text/plain")


# ----------------------- Прогоны и таблица-лог (БД) --------------------------

@app.get("/api/runs")
async def api_runs() -> list[dict]:
    return db.list_runs()


@app.get("/api/runs/{run_id}")
async def api_run(run_id: str) -> dict:
    run = db.get_run(run_id)
    if not run:
        raise HTTPException(404, "Прогон не найден.")
    return run


@app.delete("/api/runs/{run_id}")
async def api_delete_run(run_id: str) -> dict:
    db.delete_run(run_id)
    return {"deleted": True}


@app.get("/api/runs/{run_id}/messages")
async def api_messages(run_id: str, author: str = "", authors: str = "",
                       after: str = "", before: str = "", q: str = "",
                       role: str = "", hidden: str = "", chat: str = "",
                       q_regex: bool = False, scene: int = 0,
                       sort: str = "seq", order: str = "asc",
                       limit: int = 100, offset: int = 0) -> dict:
    if not db.get_run(run_id):
        raise HTTPException(404, "Прогон не найден.")
    names = _author_list(authors) or ([author] if author else None)
    try:
        return db.query_messages(run_id, authors=names, after=after or None,
                                 before=before or None, q=q or None, role=role or None,
                                 hidden=hidden or None, chat=chat or None,
                                 q_regex=q_regex, scene=scene or None,
                                 sort=sort, order=order,
                                 limit=limit, offset=offset)
    except re.error as exc:
        raise HTTPException(400, f"Некорректное регулярное выражение: {exc}")


@app.get("/api/runs/{run_id}/authors")
async def api_authors(run_id: str) -> list[dict]:
    return db.list_authors(run_id)


@app.get("/api/runs/{run_id}/chats")
async def api_chats(run_id: str) -> list[dict]:
    return db.list_chats(run_id)


@app.get("/api/runs/{run_id}/scenes")
async def api_scenes(run_id: str) -> list[dict]:
    return db.list_scenes(run_id)


@app.patch("/api/messages/{msg_id}")
async def api_update_message(msg_id: int, payload: dict) -> dict:
    ok = db.update_message(
        msg_id,
        author=payload.get("author"), content=payload.get("content"),
        role=payload.get("role"), hidden=payload.get("hidden"),
        scene_title=payload.get("scene_title"), note=payload.get("note"),
    )
    if not ok:
        raise HTTPException(404, "Сообщение не найдено или нечего менять.")
    return {"updated": True}


@app.delete("/api/messages/{msg_id}")
async def api_delete_message(msg_id: int) -> dict:
    if not db.delete_message(msg_id):
        raise HTTPException(404, "Сообщение не найдено.")
    return {"deleted": True}


@app.post("/api/runs/{run_id}/messages/delete")
async def api_bulk_delete(run_id: str, payload: dict) -> dict:
    """Массовое удаление: по списку id и/или по автору (все сообщения автора)."""
    n = db.delete_messages(run_id, ids=payload.get("ids"), author=payload.get("author"))
    return {"deleted": n}


@app.post("/api/runs/{run_id}/rename-author")
async def api_rename_author(run_id: str, payload: dict) -> dict:
    old = (payload.get("from") or "").strip()
    new = (payload.get("to") or "").strip()
    if not old or not new:
        raise HTTPException(400, "Нужны непустые поля from и to.")
    n = db.rename_author(run_id, old, new)
    return {"updated": n}


@app.post("/api/runs/{run_id}/merge-authors")
async def api_merge_authors(run_id: str, payload: dict) -> dict:
    """Сводит несколько написаний имени персонажа к одному каноническому."""
    sources = [s.strip() for s in (payload.get("sources") or []) if s and s.strip()]
    target = (payload.get("target") or "").strip()
    if not sources or not target:
        raise HTTPException(400, "Нужны sources и target.")
    return {"updated": db.merge_authors(run_id, sources, target)}


# ------------------- Разрезание, вставка, объединение ------------------------

def _known_authors(run_id: str) -> set[str]:
    return {a["author"] for a in db.list_authors(run_id) if a["author"]}


def _author_list(raw: str) -> list[str] | None:
    """Параметр authors — имена через перевод строки (запятая может быть в имени)."""
    names = [n for n in (raw or "").split("\n") if n.strip()]
    return names or None


def _sender_of(msg: dict) -> tuple[str, str]:
    """
    Кто на самом деле отправил сообщение: (id, ник Discord).

    У эмбедов автор сообщения — бот, а настоящий игрок лежит в данных
    слэш-команды (`interaction_metadata`, у старых сообщений `interaction`).
    Если их нет — остаётся автор сообщения.
    """
    for key in ("interaction_metadata", "interaction"):
        user = (msg.get(key) or {}).get("user") or {}
        if user.get("id"):
            return (str(user["id"]),
                    user.get("global_name") or user.get("username") or "")
    author = msg.get("author") or {}
    return (str(author.get("id") or ""),
            author.get("global_name") or author.get("username") or "")


def _profile_for(prefs: dict, author: str | None = None,
                 overrides: dict | None = None) -> narrative.MarkupProfile:
    """
    Профиль разметки: общий на прогон, поверх — личный профиль персонажа,
    поверх — то, что пришло в запросе (галочки в диалоге).

    Конвенция «что значит **» — свойство игрока, а не текста, поэтому личный
    профиль перебивает общий.
    """
    data = dict(prefs.get("markup") or {})
    if author:
        data.update((prefs.get("author_markup") or {}).get(author) or {})
    data.update(overrides or {})
    return narrative.MarkupProfile.from_dict(data)


def _request_markup(payload: dict) -> dict:
    """Переопределения профиля, пришедшие в теле запроса (только заданные)."""
    keys = ("strongem", "strong", "em", "plain", "strip_markup")
    return {k: payload[k] for k in keys if k in payload and payload[k] is not None}


def _style_rules(prefs: dict) -> dict[tuple, dict[str, str]]:
    """Выученные правила стилей прогона: «форма строки → роли её кусков»."""
    return narrative.load_style_rules(prefs.get("style_rules"))


def _segment(text: str, *, prefs: dict, author: str, known: set[str],
             mode: str, overrides: dict) -> list[narrative.Segment]:
    return narrative.segment_text(
        text, mode=mode, known=known,
        profile=_profile_for(prefs, author, overrides),
        rules=_style_rules(prefs))


def _to_parts(segments: list[narrative.Segment], base_author: str,
              extract: bool) -> list[dict]:
    """Куски разбора → заготовки сообщений для db.split_message."""
    return [{"content": seg.text,
             "author": (seg.author if extract else None) or base_author,
             "role": seg.role}
            for seg in segments]


@app.post("/api/messages/{msg_id}/split")
async def api_split_message(msg_id: int, payload: dict) -> dict:
    """
    Режет сообщение по выделению на «до / выделенное / после».

    Пустые части отбрасываются, поэтому получается 2 или 3 сообщения; все — с
    тем же временем и подряд в порядке повествования. Роль и имя каждой части
    определяются разбором — как если бы она пришла отдельным сообщением.
    """
    msg = db.get_message(msg_id)
    if not msg:
        raise HTTPException(404, "Сообщение не найдено.")
    fragments = narrative.split_at_selection(
        msg["content"], int(payload.get("start", 0)), int(payload.get("end", 0)))
    if len(fragments) < 2:
        raise HTTPException(400, "Выделение не делит сообщение на части.")

    prefs = db.get_prefs(msg["run_id"])
    known = _known_authors(msg["run_id"])
    overrides = _request_markup(payload)
    extract = payload.get("extract_author", True)
    parts: list[dict] = []
    for fragment in fragments:
        segments = _segment(fragment, prefs=prefs, author=msg["author"], known=known,
                            mode="lines", overrides=overrides)
        parts.extend(_to_parts(segments, msg["author"], extract)
                     or [{"content": fragment, "author": msg["author"], "role": ""}])
    rows = db.split_message(msg_id, parts)
    if rows is None:
        raise HTTPException(400, "Разрезать не получилось.")
    return {"items": rows}


@app.post("/api/messages/{msg_id}/split-auto")
async def api_split_auto(msg_id: int, payload: dict) -> dict:
    """Разрезание одного сообщения по разметке / строкам / абзацам."""
    msg = db.get_message(msg_id)
    if not msg:
        raise HTTPException(404, "Сообщение не найдено.")
    prefs = db.get_prefs(msg["run_id"])
    segments = _segment(msg["content"], prefs=prefs, author=msg["author"],
                        known=_known_authors(msg["run_id"]),
                        mode=(payload.get("mode") or "smart").strip(),
                        overrides=_request_markup(payload))
    if len(segments) < 2:
        raise HTTPException(400, "В этом сообщении нечего разделять.")
    parts = _to_parts(segments, msg["author"], payload.get("extract_author", True))
    rows = db.split_message(msg_id, parts)
    if rows is None:
        raise HTTPException(400, "Разрезать не получилось.")
    return {"items": rows}


@app.post("/api/messages/{msg_id}/preview-split")
async def api_preview_split(msg_id: int, payload: dict) -> dict:
    """Как разберётся это сообщение при текущих настройках — без изменений в БД."""
    msg = db.get_message(msg_id)
    if not msg:
        raise HTTPException(404, "Сообщение не найдено.")
    segments = _segment(msg["content"], prefs=db.get_prefs(msg["run_id"]),
                        author=msg["author"], known=_known_authors(msg["run_id"]),
                        mode=(payload.get("mode") or "smart").strip(),
                        overrides=_request_markup(payload))
    return {"id": msg_id, "author": msg["author"], "before": msg["content"],
            "parts": _to_parts(segments, msg["author"],
                               payload.get("extract_author", True))}


@app.post("/api/runs/{run_id}/preview-text")
async def api_preview_text(run_id: str, payload: dict) -> dict:
    """Разбор произвольного текста — площадка для подбора профиля разметки."""
    segments = _segment(payload.get("text") or "", prefs=db.get_prefs(run_id),
                        author=(payload.get("author") or "").strip(),
                        known=_known_authors(run_id),
                        mode=(payload.get("mode") or "smart").strip(),
                        overrides=_request_markup(payload))
    return {"parts": _to_parts(segments, (payload.get("author") or "").strip(), True)}


@app.post("/api/runs/{run_id}/messages")
async def api_insert_message(run_id: str, payload: dict) -> dict:
    """Вставляет пустое сообщение рядом с указанным (кнопка «+» в таблице)."""
    if not db.get_run(run_id):
        raise HTTPException(404, "Прогон не найден.")
    row = db.insert_message(
        run_id, after_id=payload.get("after_id"), before_id=payload.get("before_id"),
        author=(payload.get("author") or "").strip(),
        content=(payload.get("content") or "").strip(),
        role=(payload.get("role") or "").strip(),
    )
    if row is None:
        raise HTTPException(400, "Некуда вставлять: соседнее сообщение не найдено.")
    return row


@app.post("/api/runs/{run_id}/messages/merge")
async def api_merge_messages(run_id: str, payload: dict) -> dict:
    """Склеивает выбранные сообщения в одно (в порядке повествования)."""
    ids = payload.get("ids") or []
    if len(ids) < 2:
        raise HTTPException(400, "Нужно выбрать хотя бы два сообщения.")
    row = db.merge_messages(run_id, ids, separator=payload.get("separator", "\n"))
    if row is None:
        raise HTTPException(400, "Объединить не получилось.")
    return row


@app.post("/api/messages/{msg_id}/move")
async def api_move_message(msg_id: int, payload: dict) -> dict:
    ok = db.move_message(msg_id, after_id=payload.get("after_id"),
                         before_id=payload.get("before_id"),
                         direction=payload.get("direction"))
    if not ok:
        raise HTTPException(400, "Двигать некуда.")
    return {"moved": True}


@app.post("/api/messages/{msg_id}/duplicate")
async def api_duplicate_message(msg_id: int) -> dict:
    row = db.duplicate_message(msg_id)
    if row is None:
        raise HTTPException(404, "Сообщение не найдено.")
    return row


# --------------------------- Массовые операции -------------------------------

def _scope_rows(run_id: str, payload: dict) -> list[dict]:
    """
    Строки, на которые действует массовая операция.

    Либо явный список `ids` (выделенные строки), либо текущие фильтры таблицы —
    чтобы «применить ко всему, что на экране» вело себя предсказуемо.
    """
    filters = payload.get("filters") or {}
    return db.select_ids(
        run_id, ids=payload.get("ids"),
        authors=filters.get("authors"), q=filters.get("q") or None,
        role=filters.get("role") or None, chat=filters.get("chat") or None,
        after=filters.get("after") or None, before=filters.get("before") or None,
        hidden=filters.get("hidden") or "all",
        q_regex=bool(filters.get("q_regex")),
        scene=filters.get("scene") or None,
    )


def _diff_preview(changes: list[dict], limit: int = 40) -> dict:
    return {"changed": len(changes), "items": changes[:limit]}


@app.post("/api/runs/{run_id}/replace")
async def api_replace(run_id: str, payload: dict) -> dict:
    """Поиск и замена по области действия. preview=true — только показать diff."""
    find = payload.get("find") or ""
    if not find:
        raise HTTPException(400, "Нечего искать.")
    repl = payload.get("replace") or ""
    regex = bool(payload.get("regex"))
    case = bool(payload.get("case"))
    changes: list[dict] = []
    updates: dict[int, str] = {}
    try:
        for row in _scope_rows(run_id, payload):
            new, n = narrative.apply_replace(row["content"], find, repl,
                                             regex=regex, case=case)
            if n and new != row["content"]:
                updates[row["id"]] = new
                changes.append({"id": row["id"], "author": row["author"],
                                "before": row["content"], "after": new, "hits": n})
    except re.error as exc:
        raise HTTPException(400, f"Некорректное регулярное выражение: {exc}")

    if payload.get("preview"):
        return _diff_preview(changes)
    label = f"Замена «{find}» → «{repl}» ({len(updates)})"
    return {"changed": db.apply_content_updates(run_id, updates, label=label)}


@app.post("/api/runs/{run_id}/cleanup")
async def api_cleanup(run_id: str, payload: dict) -> dict:
    """Пакетная чистка текста выбранными операциями (см. narrative.CLEANUP_OPS)."""
    ops = [o for o in (payload.get("ops") or []) if o in narrative.CLEANUP_OPS]
    if not ops:
        raise HTTPException(400, "Не выбрана ни одна операция чистки.")
    mentions = _mention_names(run_id)
    changes: list[dict] = []
    updates: dict[int, str] = {}
    for row in _scope_rows(run_id, payload):
        new = narrative.cleanup_text(row["content"], ops, mentions=mentions)
        if new != row["content"]:
            updates[row["id"]] = new
            changes.append({"id": row["id"], "author": row["author"],
                            "before": row["content"], "after": new, "hits": 1})
    if payload.get("preview"):
        return _diff_preview(changes)
    return {"changed": db.apply_content_updates(
        run_id, updates, label=f"Чистка текста ({len(updates)})")}


@app.post("/api/runs/{run_id}/auto-split")
async def api_auto_split(run_id: str, payload: dict) -> dict:
    """
    Массовое разрезание склеенных постов.

    Именно эта операция разносит «**действие**» и «(Имя) - реплика», попавшие
    в одно сообщение Discord, по отдельным строкам лога.
    """
    mode = (payload.get("mode") or "smart").strip()
    extract = payload.get("extract_author", True)
    prefs, known = db.get_prefs(run_id), _known_authors(run_id)
    overrides = _request_markup(payload)
    plan: list[tuple[int, list[dict]]] = []
    preview: list[dict] = []
    for row in _scope_rows(run_id, payload):
        segments = _segment(row["content"], prefs=prefs, author=row["author"],
                            known=known, mode=mode, overrides=overrides)
        if len(segments) < 2:
            continue
        parts = _to_parts(segments, row["author"], extract)
        plan.append((row["id"], parts))
        preview.append({"id": row["id"], "author": row["author"],
                        "before": row["content"], "parts": parts})
    if payload.get("preview"):
        return {"changed": len(plan), "items": preview[:40]}
    label = f"Авто-разделение сообщений ({len(plan)})"
    return {"changed": db.split_many(run_id, plan, label=label)}


@app.post("/api/runs/{run_id}/reparse")
async def api_reparse(run_id: str, payload: dict) -> dict:
    """
    Повторный разбор уже разрезанных сообщений: те, что делятся дальше, режет,
    а неделимым просто переставляет роль по текущему профилю.

    Нужно после смены профиля разметки — иначе пришлось бы отменять всё до
    разделения и начинать заново.
    """
    mode = (payload.get("mode") or "smart").strip()
    extract = payload.get("extract_author", True)
    prefs, known = db.get_prefs(run_id), _known_authors(run_id)
    overrides = _request_markup(payload)
    plan: list[tuple[int, list[dict]]] = []
    roles: dict[int, str] = {}
    preview: list[dict] = []
    for row in _scope_rows(run_id, payload):
        segments = _segment(row["content"], prefs=prefs, author=row["author"],
                            known=known, mode=mode, overrides=overrides)
        if len(segments) > 1:
            parts = _to_parts(segments, row["author"], extract)
            plan.append((row["id"], parts))
            preview.append({"id": row["id"], "author": row["author"],
                            "before": row["content"], "parts": parts})
        elif (segments and segments[0].role != row["role"]
              and (not row["role"] or narrative.is_informative(row["content"]))):
            # Роль не трогаем, если в тексте не осталось признаков: у разрезанного
            # куска разметка срезана, и «нарратив» означал бы не вывод, а незнание.
            roles[row["id"]] = segments[0].role
            preview.append({"id": row["id"], "author": row["author"],
                            "before": row["content"],
                            "parts": [{"content": segments[0].text,
                                       "author": row["author"],
                                       "role": segments[0].role}]})
    if payload.get("preview"):
        return {"changed": len(plan) + len(roles), "items": preview[:40]}
    changed = db.split_many(run_id, plan, label=f"Повторный разбор ({len(plan)})")
    changed += db.apply_field_updates(run_id, "role", roles,
                                      label=f"Повторный разбор: роли ({len(roles)})")
    return {"changed": changed}


@app.post("/api/runs/{run_id}/detect-roles")
async def api_detect_roles(run_id: str, payload: dict) -> dict:
    """Расставляет роли (речь / действие / нарратив / OOC) по эвристике."""
    updates: dict[int, str] = {}
    preview: list[dict] = []
    overwrite = bool(payload.get("overwrite"))
    prefs = db.get_prefs(run_id)
    overrides = _request_markup(payload)
    for row in _scope_rows(run_id, payload):
        if row["role"] and not overwrite:
            continue
        if row["role"] and not narrative.is_informative(row["content"]):
            continue  # перезаписывать нечем — в тексте не осталось признаков роли
        role = narrative.detect_role(
            row["content"], profile=_profile_for(prefs, row["author"], overrides),
            rules=_style_rules(prefs))
        if role != row["role"]:
            updates[row["id"]] = role
            preview.append({"id": row["id"], "author": row["author"],
                            "before": row["content"], "after": role, "hits": 1})
    if payload.get("preview"):
        return _diff_preview(preview)
    return {"changed": db.apply_field_updates(
        run_id, "role", updates, label=f"Разметка ролей ({len(updates)})")}


@app.post("/api/runs/{run_id}/invert-roles")
async def api_invert_roles(run_id: str, payload: dict) -> dict:
    """Меняет речь и действие местами — когда конвенция угадана наоборот."""
    updates = {row["id"]: narrative.invert_role(row["role"])
               for row in _scope_rows(run_id, payload)
               if row["role"] in (narrative.ROLE_SPEECH, narrative.ROLE_ACTION)}
    if payload.get("preview"):
        return {"changed": len(updates), "items": []}
    return {"changed": db.apply_field_updates(
        run_id, "role", updates, label=f"Инверсия ролей ({len(updates)})")}


@app.post("/api/runs/{run_id}/merge-runs")
async def api_merge_runs(run_id: str, payload: dict) -> dict:
    """
    Склеивает подряд идущие сообщения одного персонажа: реплики с репликами,
    действия с действиями. Разные роли не смешиваются — иначе речь утонет
    в описании.
    """
    rows = _scope_rows(run_id, payload)
    same_role = payload.get("same_role", True)
    groups: list[list[int]] = []
    current: list[dict] = []

    def flush() -> None:
        if len(current) > 1:
            groups.append([r["id"] for r in current])
        current.clear()

    for row in rows:
        if current:
            prev = current[-1]
            same = (row["author"] == prev["author"]
                    and row["chat_name"] == prev["chat_name"]
                    and not row["scene_title"]
                    and (not same_role or row["role"] == prev["role"]))
            if not same:
                flush()
        current.append(row)
    flush()

    if payload.get("preview"):
        by_id = {r["id"]: r for r in rows}
        items = [{"id": g[0], "author": by_id[g[0]]["author"],
                  "before": "\n".join(by_id[i]["content"] for i in g),
                  "after": "\n".join(by_id[i]["content"] for i in g), "hits": len(g)}
                 for g in groups[:40]]
        return {"changed": sum(len(g) for g in groups) - len(groups), "items": items}

    merged = db.merge_groups(run_id, groups, separator=payload.get("separator", "\n"),
                             label=f"Склейка подряд идущих ({len(groups)})")
    return {"changed": merged}


@app.post("/api/runs/{run_id}/rename-authors-regex")
async def api_rename_regex(run_id: str, payload: dict) -> dict:
    """Массовое переименование персонажей по регулярке (с группами \\1, \\2)."""
    find, repl = payload.get("find") or "", payload.get("replace") or ""
    if not find:
        raise HTTPException(400, "Нечего искать.")
    mapping: dict[str, str] = {}
    try:
        for entry in db.list_authors(run_id):
            new, n = narrative.apply_replace(entry["author"], find, repl, regex=True,
                                             case=bool(payload.get("case")))
            if n and new.strip() and new != entry["author"]:
                mapping[entry["author"]] = new.strip()
    except re.error as exc:
        raise HTTPException(400, f"Некорректное регулярное выражение: {exc}")
    if payload.get("preview"):
        return {"changed": len(mapping),
                "items": [{"id": 0, "author": old, "before": old, "after": new,
                           "hits": 1} for old, new in list(mapping.items())[:40]]}
    return {"changed": db.rename_authors_map(
        run_id, mapping, label=f"Переименование по маске ({len(mapping)})")}


@app.post("/api/runs/{run_id}/messages/set")
async def api_bulk_set(run_id: str, payload: dict) -> dict:
    """Массово ставит роль / скрытие / автора выбранным сообщениям."""
    ids = payload.get("ids") or []
    if not ids:
        raise HTTPException(400, "Не выбрано ни одного сообщения.")
    fields = {k: payload[k] for k in ("role", "hidden", "author") if k in payload}
    if not fields:
        raise HTTPException(400, "Нечего менять.")
    labels = {"role": "Роль", "hidden": "Видимость", "author": "Автор"}
    label = f"{labels[next(iter(fields))]}: массовая правка ({len(ids)})"
    return {"changed": db.bulk_set(run_id, ids, label=label, **fields)}


# ------------------------------ Отмена правок --------------------------------

@app.post("/api/runs/{run_id}/undo")
async def api_undo(run_id: str) -> dict:
    label = db.undo(run_id)
    if label is None:
        raise HTTPException(400, "Отменять нечего.")
    return {"label": label}


@app.post("/api/runs/{run_id}/redo")
async def api_redo(run_id: str) -> dict:
    label = db.redo(run_id)
    if label is None:
        raise HTTPException(400, "Повторять нечего.")
    return {"label": label}


@app.get("/api/runs/{run_id}/history")
async def api_history(run_id: str, limit: int = 30) -> dict:
    return db.history(run_id, limit)


# ------------------- Настройки разбора, ники, аудит --------------------------

def _mention_names(run_id: str) -> dict[str, str]:
    """Словарь id → ник Discord: собранный при скрэппинге плюс правки вручную."""
    prefs = db.get_prefs(run_id)
    names = dict(prefs.get("mentions") or {})
    # Каналы прогона известны и так — упоминание <#id> расшифровывается само.
    for channel in (db.get_run(run_id) or {}).get("channels", []):
        names.setdefault(str(channel.get("id")), str(channel.get("name") or ""))
    return {k: v for k, v in names.items() if v}


@app.get("/api/runs/{run_id}/prefs")
async def api_get_prefs(run_id: str) -> dict:
    if not db.get_run(run_id):
        raise HTTPException(404, "Прогон не найден.")
    prefs = db.get_prefs(run_id)
    return {
        "markup": narrative.MarkupProfile.from_dict(prefs.get("markup")).to_dict(),
        "author_markup": prefs.get("author_markup") or {},
        "mentions": prefs.get("mentions") or {},
        "style_rules": narrative.dump_style_rules(_style_rules(prefs)),
    }


@app.patch("/api/runs/{run_id}/prefs")
async def api_set_prefs(run_id: str, payload: dict) -> dict:
    if not db.get_run(run_id):
        raise HTTPException(404, "Прогон не найден.")
    patch: dict = {}
    if "markup" in payload:
        patch["markup"] = narrative.MarkupProfile.from_dict(payload["markup"]).to_dict()
    if "author_markup" in payload:
        # Пустой профиль персонажа = вернуться к общему, поэтому не сливаем, а заменяем.
        patch["author_markup"] = {
            name: narrative.MarkupProfile.from_dict(data).to_dict()
            for name, data in (payload["author_markup"] or {}).items() if data
        }
    if "mentions" in payload:
        patch["mentions"] = {str(k): str(v).strip()
                             for k, v in (payload["mentions"] or {}).items()}
    if "style_rules" in payload:
        patch["style_rules"] = narrative.dump_style_rules(
            narrative.load_style_rules(payload["style_rules"]))
    return db.update_prefs(run_id, patch)


@app.get("/api/runs/{run_id}/mentions")
async def api_mentions(run_id: str) -> dict:
    """Все упоминания, встреченные в логе: где сколько и знаем ли мы ник."""
    known = dict(db.get_prefs(run_id).get("mentions") or {})
    for channel in (db.get_run(run_id) or {}).get("channels", []):
        known.setdefault(str(channel.get("id")), str(channel.get("name") or ""))
    counts: dict[str, int] = {}
    for row in db.iter_run_messages(run_id, include_hidden=True):
        for mention_id in narrative.found_mentions(row["content"]):
            counts[mention_id] = counts.get(mention_id, 0) + 1
    items = [{"id": mid, "count": n, "name": known.get(mid, "")}
             for mid, n in sorted(counts.items(), key=lambda kv: -kv[1])]
    return {"items": items, "unresolved": sum(1 for i in items if not i["name"])}


# ------------------------------ Стили разметки -------------------------------
#
# Стиль — группа строк с одинаковой ФОРМОЙ (см. narrative.signature). Размечая
# одну строку, пользователь размечает всю группу: конвенция «что значит **» —
# свойство текста, а не человека, поэтому группировка идёт по форме, а не по
# имени персонажа и не по отправителю.

def _cluster_lines(run_id: str) -> dict[tuple, list[dict]]:
    """Строки прогона, разложенные по форме. Порядок внутри группы — как в логе."""
    groups: dict[tuple, list[dict]] = {}
    for row in db.iter_run_messages(run_id, include_hidden=True):
        for line in (row["content"] or "").split("\n"):
            if not line.strip():
                continue
            sig = narrative.signature(line)
            if not sig:
                continue
            groups.setdefault(sig, []).append({"id": row["id"], "text": line.strip(),
                                               "author": row["author"]})
    return groups


def _style_item(sig: tuple, lines: list[dict], rules: dict, samples: int = 3) -> dict:
    """Группа для списка стилей: подпись, размер, примеры и что уже назначено."""
    seen: set[str] = set()
    examples = []
    for line in lines:
        if line["text"] in seen:
            continue
        seen.add(line["text"])
        examples.append(line)
        if len(examples) >= samples:
            break
    return {
        "sig": narrative.sig_to_json(sig),
        "label": narrative.signature_label(sig),
        "count": len(lines),
        "kinds": narrative.signature_kinds(sig),
        "roles": rules.get(sig) or {},
        "examples": examples,
    }


@app.get("/api/runs/{run_id}/styles")
async def api_styles(run_id: str) -> dict:
    """Все формы строк прогона — от самой частой к редким."""
    if not db.get_run(run_id):
        raise HTTPException(404, "Прогон не найден.")
    rules = _style_rules(db.get_prefs(run_id))
    groups = _cluster_lines(run_id)
    items = [_style_item(sig, lines, rules) for sig, lines in groups.items()]
    items.sort(key=lambda i: (-i["count"], i["label"]))
    return {"items": items,
            "assigned": sum(1 for i in items if i["roles"]),
            "lines": sum(i["count"] for i in items)}


@app.post("/api/runs/{run_id}/styles")
async def api_set_style(run_id: str, payload: dict) -> dict:
    """
    Запоминает правило для формы и (если не preview) перебирает ею прогон.

    Пустой `roles` стирает правило — форма возвращается к автоопределению.
    """
    if not db.get_run(run_id):
        raise HTTPException(404, "Прогон не найден.")
    sig = narrative.sig_from_json(payload.get("sig"))
    if not sig:
        raise HTTPException(400, "Не указана форма строки.")

    roles = {k: v for k, v in (payload.get("roles") or {}).items()
             if v in narrative.ROLES}
    prefs = db.get_prefs(run_id)
    rules = _style_rules(prefs)
    if roles:
        rules[sig] = roles
    else:
        rules.pop(sig, None)

    changed = _apply_rules(run_id, prefs, rules, only=sig,
                           preview=bool(payload.get("preview")))
    if payload.get("preview"):
        return {"label": narrative.signature_label(sig), **changed}
    db.update_prefs(run_id, {"style_rules": narrative.dump_style_rules(rules)})
    return {"label": narrative.signature_label(sig), **changed}


def _apply_rules(run_id: str, prefs: dict, rules: dict, *,
                 only: tuple | None = None, preview: bool = False) -> dict:
    """
    Переставляет роли у сообщений, чья форма подпадает под правила.

    Роль ставится только целым сообщениям: у уже разрезанного лога строка и
    сообщение — одно и то же, а у неразрезанного трогать роль по одной из строк
    было бы враньём. Поэтому берём сообщения из одной строки.
    """
    updates: dict[int, str] = {}
    items: list[dict] = []
    for row in db.iter_run_messages(run_id, include_hidden=True):
        text = (row["content"] or "").strip()
        if not text or "\n" in text:
            continue
        sig = narrative.signature(text)
        if not sig or (only is not None and sig != only):
            continue
        segments = narrative.segment_line(
            text, known=_known_authors(run_id),
            profile=_profile_for(prefs, row["author"]), rules=rules)
        if not segments:
            continue
        role = segments[0].role
        if role and role != row["role"]:
            updates[row["id"]] = role
            items.append({"id": row["id"], "author": row["author"],
                          "before": row["content"], "after": role, "hits": 1})
    if preview:
        return {"changed": len(updates), "items": items[:40]}
    db.apply_field_updates(run_id, "role", updates,
                           label=f"Стиль разметки ({len(updates)})")
    return {"changed": len(updates), "items": items[:40]}


@app.post("/api/messages/{msg_id}/paint")
async def api_paint(msg_id: int, payload: dict) -> dict:
    """
    Мазок по выделению: кусок становится отдельным постом с заданной ролью.

    Это разрез и простановка роли одним движением — ровно то, что раньше делали
    двумя операциями. Заодно смотрим, легло ли выделение на границы куска
    разметки: если да, из мазка выводится правило для всей такой формы, и
    ответ говорит, скольких ещё строк оно бы коснулось.
    """
    msg = db.get_message(msg_id)
    if not msg:
        raise HTTPException(404, "Сообщение не найдено.")
    role = str(payload.get("role") or "")
    if role not in narrative.ROLES:
        raise HTTPException(400, "Неизвестная роль.")

    content = msg["content"] or ""
    start, end = int(payload.get("start", 0)), int(payload.get("end", 0))
    start, end = max(0, min(start, len(content))), max(0, min(end, len(content)))
    if start >= end:
        raise HTTPException(400, "Пустое выделение.")

    line, offset = _line_at(content, start)
    low, high, kind = narrative.snap_to_span(line, start - offset, end - offset)
    sig = narrative.signature(line)
    if kind:
        # Подтянулись к границам куска — режем по ним, а не по тому, что успела
        # захватить мышь: обрамление разметки должно уйти вместе со своим текстом.
        start, end = low + offset, high + offset
    # Считаем ДО разреза: после него закрашенная строка сменит форму и выпадет
    # из своей же группы, а полоска показывает «сколько таких ещё».
    matches = len(_cluster_lines(msg["run_id"]).get(sig) or []) if kind else 0

    # Помним, какой из кусков закрашен: после отбрасывания пустых по индексу
    # его уже не найти, а роль надо поставить именно ему.
    # Клей на стыке с закрашенным куском («**действие** - реплика») после
    # разреза повис бы огрызком, поэтому срезаем — но только сторону разреза.
    glue = bool(kind)
    chunks = [
        (narrative.trim_glue(content[:start], tail=glue), False),
        (content[start:end].strip(), True),
        (narrative.trim_glue(content[end:], head=glue), False),
    ]
    chunks = [(t, painted) for t, painted in chunks if t]

    if len(chunks) < 2:
        # Выделено всё сообщение целиком — резать нечего, просто ставим роль.
        db.update_message(msg_id, role=role)
        rows = [db.get_message(msg_id)]
    else:
        prefs, known = db.get_prefs(msg["run_id"]), _known_authors(msg["run_id"])
        parts: list[dict] = []
        for text, painted in chunks:
            segments = _segment(text, prefs=prefs, author=msg["author"],
                                known=known, mode="lines", overrides={})
            made = (_to_parts(segments, msg["author"], True)
                    or [{"content": text, "author": msg["author"], "role": ""}])
            if painted:
                for part in made:
                    part["role"] = role
            parts.extend(made)
        rows = db.split_message(msg_id, parts)
        if rows is None:
            raise HTTPException(400, "Разрезать не получилось.")

    return {
        "items": rows,
        "rule": {"sig": narrative.sig_to_json(sig), "kind": kind, "role": role,
                 "label": narrative.signature_label(sig)} if kind else None,
        "matches": matches,
    }


def _line_at(text: str, pos: int) -> tuple[str, int]:
    """Строка, в которую попал символ, и её смещение от начала сообщения."""
    start = text.rfind("\n", 0, pos) + 1
    end = text.find("\n", pos)
    if end < 0:
        end = len(text)
    return (text[start:end], start)


@app.get("/api/runs/{run_id}/audit")
async def api_audit(run_id: str) -> dict:
    """
    Что в логе ещё стоит посмотреть: без роли, делится дальше, подряд идущие
    одного персонажа, нерасшифрованные упоминания, остатки OOC.
    """
    rows = db.iter_run_messages(run_id, include_hidden=True)
    prefs, known = db.get_prefs(run_id), _known_authors(run_id)
    no_role = splittable = ooc = hidden = 0
    mention_ids: set[str] = set()
    runs_of_same = 0
    prev: dict | None = None
    for row in rows:
        if not row["role"]:
            no_role += 1
        if row["role"] == narrative.ROLE_OOC:
            ooc += 1
        if row["hidden"]:
            hidden += 1
        mention_ids |= narrative.found_mentions(row["content"])
        if len(_segment(row["content"], prefs=prefs, author=row["author"],
                        known=known, mode="smart", overrides={})) > 1:
            splittable += 1
        if prev and prev["author"] == row["author"] and prev["role"] == row["role"] \
                and not row["scene_title"]:
            runs_of_same += 1
        prev = row
    resolved = _mention_names(run_id)
    return {
        "total": len(rows),
        "no_role": no_role,
        "splittable": splittable,
        "mergeable": runs_of_same,
        "ooc": ooc,
        "hidden": hidden,
        "scenes": len(db.list_scenes(run_id)),
        "unresolved_mentions": sum(1 for m in mention_ids if m not in resolved),
    }


def _int_list(raw: str) -> list[int]:
    """«3,17,42» → [3, 17, 42]; мусор молча отбрасываем."""
    out: list[int] = []
    for chunk in (raw or "").split(","):
        chunk = chunk.strip()
        if chunk.lstrip("-").isdigit():
            out.append(int(chunk))
    return out


def _export_scope(run_id: str, scope: dict | None) -> list[dict]:
    """
    Строки под экспорт: весь прогон, выбранные сцены, текущие фильтры таблицы
    или явно выделенные строки. Скрытые из экспорта не попадают никогда.
    """
    scope = scope or {}
    filters = scope.get("filters") or {}
    try:
        return db.export_rows(
            run_id, ids=scope.get("ids") or None, scenes=scope.get("scenes") or None,
            authors=filters.get("authors") or None, q=filters.get("q") or None,
            role=filters.get("role") or None, chat=filters.get("chat") or None,
            after=filters.get("after") or None, before=filters.get("before") or None,
            q_regex=bool(filters.get("q_regex")),
        )
    except re.error as exc:
        raise HTTPException(400, f"Некорректное регулярное выражение: {exc}")


def _export_doc(run_id: str, fmt: str,
                scope: dict | None = None) -> tuple[str, str, str]:
    """Собирает документ прогона в формате fmt. → (текст, расширение, mime)."""
    run = db.get_run(run_id)
    if not run:
        raise HTTPException(404, "Прогон не найден.")
    if fmt not in exporters.FORMATS:
        raise HTTPException(400, f"Неизвестный формат: {fmt}")
    stored = config_store.load()
    cfg = _cfg_from_params({**stored, **run.get("params", {})})
    rows = _export_scope(run_id, scope)
    doc = exporters.build(fmt, rows, cfg, run=run)
    ext, mime = exporters.FORMATS[fmt]
    return doc, ext, mime


def _attachment(doc: str, ext: str, mime: str, run_id: str) -> Response:
    filename = f"scrape-{run_id}{ext}"
    return Response(content=doc, media_type=mime,
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@app.get("/api/runs/{run_id}/document")
async def api_document(run_id: str, format: str = "story", scenes: str = "",
                       ids: str = "") -> dict:
    """Тот же документ, что и экспорт, но текстом в JSON — для панели предпросмотра."""
    scope = {"scenes": _int_list(scenes), "ids": _int_list(ids)}
    doc, _, _ = _export_doc(run_id, format, scope)
    return {"format": format, "text": doc}


@app.get("/api/runs/{run_id}/export")
async def api_export(run_id: str, format: str = "txt", scenes: str = "",
                     ids: str = ""):
    """Скачивание ссылкой: область задаётся списками id сцен/строк в query."""
    scope = {"scenes": _int_list(scenes), "ids": _int_list(ids)}
    doc, ext, mime = _export_doc(run_id, format, scope)
    return _attachment(doc, ext, mime, run_id)


@app.post("/api/runs/{run_id}/export")
async def api_export_post(run_id: str, payload: dict):
    """
    То же скачивание, но областью может быть длинный список выделенных строк
    или фильтры таблицы — в query-строку они бы не влезли.
    """
    doc, ext, mime = _export_doc(run_id, payload.get("format", "txt"), payload)
    return _attachment(doc, ext, mime, run_id)


@app.post("/api/runs/{run_id}/export/preview")
async def api_export_preview(run_id: str, payload: dict) -> dict:
    """Предпросмотр документа под ту же область — текстом, без скачивания."""
    fmt = payload.get("format", "story")
    doc, _, _ = _export_doc(run_id, fmt, payload)
    rows = _export_scope(run_id, payload)
    return {"format": fmt, "text": doc, "rows": len(rows)}


@app.post("/api/runs/{run_id}/upload")
async def api_upload(run_id: str, payload: dict) -> dict:
    """Экспортирует текущее состояние прогона из БД и заливает в Nextcloud."""
    fmt = payload.get("format", "obsidian")
    doc, ext, _ = _export_doc(run_id, fmt, payload)
    stored = config_store.load()
    try:
        nc = nextcloud.NextcloudConfig.from_mapping(stored)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    tmp = OUTPUT_DIR / f"export-{run_id}{ext}"
    tmp.write_text(doc, encoding="utf-8")
    ts_tag = datetime.now().strftime("%Y%m%d-%H%M%S")
    filename = (payload.get("filename") or f"scrape-{ts_tag}").strip()
    if not filename.endswith(ext):
        filename += ext
    try:
        remote_path, link = await nextcloud.upload_and_share(
            nc, str(tmp), filename,
            remote_dir=(payload.get("dest_dir") or "").strip() or None,
            share=payload.get("share", True),
        )
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, f"Nextcloud: {exc}")
    return {"remote_path": remote_path, "link": link}


# SPA: отдаём собранный фронтенд, а на неизвестные пути — index.html
# (клиентский роутинг react-router). Объявляем последним, /api/* уже разобраны выше.
@app.get("/{full_path:path}")
async def spa(full_path: str):
    if full_path.startswith("api"):
        raise HTTPException(404, "Not found")
    if full_path:
        candidate = (STATIC_DIR / full_path).resolve()
        if candidate.is_file() and STATIC_DIR.resolve() in candidate.parents:
            return FileResponse(candidate)
    if INDEX_FILE.exists():
        return FileResponse(INDEX_FILE)
    raise HTTPException(404, "UI не собран (frontend/dist отсутствует).")
