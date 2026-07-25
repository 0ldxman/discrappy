// Таблица-лог прогона: правка, разрезание и сборка повествования из сырых
// сообщений Discord. Порядок строк задаёт seq (см. db.py), поэтому вставленное
// вручную сообщение и половинки разрезанного стоят там, где их ожидаешь.

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Link, useParams } from "react-router-dom";
import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, type ScopedPayload } from "../api";
import { selectionOffsets, type Offsets } from "../lib/selection";
import { useToast } from "../ui/toast";
import ContextMenu, { type MenuItem, type MenuPosition } from "../ui/ContextMenu";
import { ConfirmModal, PromptModal } from "../ui/Modal";
import CharactersPanel from "../components/CharactersPanel";
import ScenesNav from "../components/ScenesNav";
import StoryPane from "../components/StoryPane";
import ToolsModal, { type Tab as ToolsTab } from "../components/ToolsModal";
import UploadModal from "../components/UploadModal";
import PaintPalette, { type PaintPoint } from "../ui/PaintPalette";
import {
  KIND_LABELS,
  ROLE_LABELS,
  type Audit, type ExportFormat, type Message, type Role, type Scene,
  type SpanKind, type Signature,
} from "../types";

const PAGE = 200;

const ROLE_ICONS: Record<Exclude<Role, "">, string> = {
  speech: "💬", action: "🎬", narration: "📖", ooc: "🔇",
};

/** Ленивое подтверждение/ввод: модалка описывается данными, а не JSX. */
type Dialog =
  | { kind: "confirm"; title: string; message: string; label: string; run: () => void }
  | { kind: "prompt"; title: string; label: string; initial: string; confirm: string;
      options?: string[]; run: (v: string) => void };

export default function RunTablePage() {
  const { runId = "" } = useParams();
  const toast = useToast();
  const qc = useQueryClient();

  // --- Фильтры и вид ---
  const [activeAuthors, setActiveAuthors] = useState<Set<string>>(new Set());
  const [q, setQ] = useState("");
  const [qRegex, setQRegex] = useState(false);
  const [after, setAfter] = useState("");
  const [before, setBefore] = useState("");
  const [role, setRole] = useState("");
  const [chat, setChat] = useState("");
  const [showHidden, setShowHidden] = useState(false);
  const [sceneFilter, setSceneFilter] = useState(0); // id сообщения — начала сцены
  const [sort, setSort] = useState("seq");
  const [order, setOrder] = useState<"asc" | "desc">("asc");
  const [charsOpen, setCharsOpen] = useState(true);
  const [storyOpen, setStoryOpen] = useState(false);
  const [storyFormat, setStoryFormat] = useState<ExportFormat>("story");

  // --- Выделение и фокус ---
  const [selected, setSelected] = useState<Set<number>>(new Set());
  const [focusId, setFocusId] = useState<number | null>(null);
  // Прыжок к сообщению: строки может ещё не быть в DOM при бесконечной прокрутке.
  const [pendingJump, setPendingJump] = useState<number | null>(null);
  const [flashId, setFlashId] = useState<number | null>(null);
  // Сообщение, у которого надо открыть поле ввода, как только строка появится.
  // Колбэк держим стабильным: иначе эффект в строке пересобирался бы на каждый
  // рендер и сбрасывал набранный текст.
  const [autoEditId, setAutoEditId] = useState<number | null>(null);
  const clearAutoEdit = useCallback(() => setAutoEditId(null), []);

  // --- Покраска: палитра у выделения и выведенное из мазка правило ---
  const [paint, setPaint] = useState<{ at: PaintPoint; msg: Message; sel: Offsets } | null>(null);
  const [rule, setRule] = useState<
    { sig: Signature; kind: SpanKind; role: Exclude<Role, "">; label: string; matches: number } | null
  >(null);

  // --- Оверлеи ---
  const [menu, setMenu] = useState<{ at: MenuPosition; msg: Message; sel: Offsets | null } | null>(null);
  const [dialog, setDialog] = useState<Dialog | null>(null);
  const [tools, setTools] = useState<ToolsTab | null>(null);
  const [uploadOpen, setUploadOpen] = useState(false);
  const searchRef = useRef<HTMLInputElement>(null);

  const runQ = useQuery({ queryKey: ["run", runId], queryFn: () => api.getRun(runId) });
  const authorsQ = useQuery({ queryKey: ["authors", runId], queryFn: () => api.getAuthors(runId) });
  const chatsQ = useQuery({ queryKey: ["chats", runId], queryFn: () => api.getChats(runId) });
  const historyQ = useQuery({ queryKey: ["history", runId], queryFn: () => api.getHistory(runId) });
  const scenesQ = useQuery({ queryKey: ["scenes", runId], queryFn: () => api.getScenes(runId) });
  const auditQ = useQuery({ queryKey: ["audit", runId], queryFn: () => api.getAudit(runId) });
  const prefsQ = useQuery({ queryKey: ["prefs", runId], queryFn: () => api.getPrefs(runId) });
  const nicks = prefsQ.data?.mentions ?? {};

  const filters = useMemo(() => ({
    authors: [...activeAuthors], q, after, before, role, chat,
    hidden: showHidden ? "all" : "", q_regex: qRegex, scene: sceneFilter,
  }), [activeAuthors, q, after, before, role, chat, showHidden, qRegex, sceneFilter]);

  const msgQ = useInfiniteQuery({
    queryKey: ["messages", runId, filters, sort, order],
    initialPageParam: 0,
    queryFn: ({ pageParam }) =>
      api.getMessages(runId, { ...filters, sort, order, limit: PAGE, offset: pageParam as number }),
    getNextPageParam: (last, pages) => {
      const loaded = pages.reduce((n, p) => n + p.items.length, 0);
      return loaded < last.total ? loaded : undefined;
    },
  });

  const items = useMemo(() => msgQ.data?.pages.flatMap((p) => p.items) ?? [], [msgQ.data]);
  const total = msgQ.data?.pages[0]?.total ?? 0;

  const invalidate = useCallback(() => {
    qc.invalidateQueries({ queryKey: ["messages", runId] });
    qc.invalidateQueries({ queryKey: ["authors", runId] });
    qc.invalidateQueries({ queryKey: ["chats", runId] });
    qc.invalidateQueries({ queryKey: ["history", runId] });
    qc.invalidateQueries({ queryKey: ["document", runId] });
    qc.invalidateQueries({ queryKey: ["scenes", runId] });
    qc.invalidateQueries({ queryKey: ["audit", runId] });
    qc.invalidateQueries({ queryKey: ["mentions", runId] });
    qc.invalidateQueries({ queryKey: ["run", runId] });
  }, [qc, runId]);

  // Все действия проходят через одну мутацию: разные тут только вызов и текст.
  const act = useMutation({
    mutationFn: async (job: { run: () => Promise<unknown>; ok?: string }) => {
      const result = await job.run();
      return { result, ok: job.ok };
    },
    onSuccess: ({ ok }) => { invalidate(); if (ok) toast(ok, "ok"); },
    onError: (e) => toast((e as Error).message, "err"),
  });
  // act.mutate стабилен между рендерами — на нём и держим идентичность call.
  const mutate = act.mutate;
  const call = useCallback(
    (run: () => Promise<unknown>, ok?: string) => mutate({ run, ok }),
    [mutate],
  );

  // --- Подгрузка следующей страницы при доскролле ---
  const sentinel = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const el = sentinel.current;
    if (!el) return;
    const io = new IntersectionObserver((entries) => {
      if (entries[0].isIntersecting && msgQ.hasNextPage && !msgQ.isFetchingNextPage) {
        msgQ.fetchNextPage();
      }
    }, { rootMargin: "600px" });
    io.observe(el);
    return () => io.disconnect();
  }, [msgQ.hasNextPage, msgQ.isFetchingNextPage, msgQ.fetchNextPage]);

  // --- Операции ---
  const undo = useCallback(() => call(() => api.undo(runId)), [call, runId]);
  const redo = useCallback(() => call(() => api.redo(runId)), [call, runId]);

  // Вставленное сообщение пустое, и попасть по нулевой высоты ячейке мышью
  // невозможно — поэтому сразу открываем у него поле ввода.
  const insertNear = useCallback((m: Message, where: "after" | "before") => {
    call(async () => {
      const created = await api.insertMessage(runId, {
        [where === "after" ? "after_id" : "before_id"]: m.id, author: m.author,
      });
      setAutoEditId(created.id);
      setFocusId(created.id);
      return created;
    }, "Сообщение вставлено");
  }, [call, runId]);

  const cutSelection = useCallback((m: Message, sel: Offsets) => {
    call(() => api.splitAtSelection(m.id, sel.start, sel.end), "Разрезано");
  }, [call]);

  /**
   * Мазок: выделенный кусок становится отдельным постом с ролью.
   *
   * Если выделение легло на границы куска разметки, сервер выводит из него
   * правило для всей такой формы строки — но не применяет его: обобщение
   * предлагается полоской, а не случается молча.
   */
  const paintSelection = useCallback((m: Message, sel: Offsets, role: Exclude<Role, "">) => {
    setPaint(null);
    window.getSelection()?.removeAllRanges();
    call(async () => {
      const res = await api.paint(m.id, { start: sel.start, end: sel.end, role });
      setRule(res.rule && res.matches > 1
        ? { sig: res.rule.sig, kind: res.rule.kind as SpanKind, role,
            label: res.rule.label, matches: res.matches }
        : null);
      return res;
    }, `Помечено: ${ROLE_LABELS[role]}`);
  }, [call]);

  const applyRule = useCallback(() => {
    if (!rule) return;
    const learned = rule;
    setRule(null);
    call(async () => {
      const res = await api.setStyle(runId, {
        sig: learned.sig, roles: { [learned.kind]: learned.role },
      });
      qc.invalidateQueries({ queryKey: ["prefs", runId] });
      return res;
    }, `Правило запомнено: ${KIND_LABELS[rule.kind]} → ${ROLE_LABELS[rule.role]}`);
  }, [call, qc, rule, runId]);

  const mergeSelected = useCallback(() => {
    if (selected.size < 2) return;
    call(async () => {
      const r = await api.mergeMessages(runId, [...selected]);
      setSelected(new Set());
      return r;
    }, "Объединено");
  }, [call, runId, selected]);

  /**
   * Смена персонажа: для выделенных сообщений, а если выделения нет — для одного.
   * Список уже встречавшихся имён идёт подсказкой, но своё вводить не запрещаем —
   * иначе нельзя было бы завести персонажа, которого в логе ещё нет.
   */
  const askAuthor = useCallback((ids: number[], initial: string) => {
    setDialog({
      kind: "prompt", title: "Персонаж",
      label: ids.length > 1 ? `Кому приписать эти сообщения (${ids.length})` : "Кому приписать сообщение",
      initial, confirm: "Применить",
      options: (authorsQ.data ?? []).map((a) => a.author),
      run: (v) => call(async () => {
        const r = await api.bulkSet(runId, ids, { author: v });
        if (ids.length > 1) setSelected(new Set());
        return r;
      }, "Персонаж проставлен"),
    });
  }, [authorsQ.data, call, runId]);

  const mergeWith = useCallback((a: Message, b: Message | undefined) => {
    if (!b) return;
    call(() => api.mergeMessages(runId, [a.id, b.id]), "Объединено");
  }, [call, runId]);

  function toggleRow(id: number) {
    setFocusId(id);
    setSelected((s) => {
      const n = new Set(s);
      n.has(id) ? n.delete(id) : n.add(id);
      return n;
    });
  }

  const allShownSelected = items.length > 0 && items.every((m) => selected.has(m.id));
  function toggleAllShown() {
    setSelected((s) => {
      const n = new Set(s);
      if (allShownSelected) items.forEach((m) => n.delete(m.id));
      else items.forEach((m) => n.add(m.id));
      return n;
    });
  }

  function setSortCol(col: string) {
    if (sort === col) setOrder((o) => (o === "asc" ? "desc" : "asc"));
    else { setSort(col); setOrder("asc"); }
  }
  const arrow = (col: string) => (sort === col ? (order === "asc" ? " ▲" : " ▼") : "");

  function toggleAuthorFilter(name: string, additive: boolean) {
    setActiveAuthors((s) => {
      if (!additive) return s.has(name) && s.size === 1 ? new Set() : new Set([name]);
      const n = new Set(s);
      n.has(name) ? n.delete(name) : n.add(name);
      return n;
    });
  }

  function resetFilters() {
    setActiveAuthors(new Set());
    setQ(""); setQRegex(false); setAfter(""); setBefore("");
    setRole(""); setChat(""); setShowHidden(false); setSceneFilter(0);
  }

  const jumpTo = useCallback((messageId: number) => setPendingJump(messageId), []);

  /**
   * Показать сообщение в общем потоке: снимаем фильтры (иначе соседей не видно)
   * и прыгаем к строке, подсветив её.
   */
  const showInContext = useCallback((messageId: number) => {
    resetFilters();
    setPendingJump(messageId);
  }, []);

  // Догружаем страницы, пока нужная строка не окажется в DOM.
  useEffect(() => {
    if (pendingJump === null) return;
    const el = document.getElementById(`msg-${pendingJump}`);
    if (el) {
      el.scrollIntoView({ block: "center", behavior: "smooth" });
      setFocusId(pendingJump);
      setFlashId(pendingJump);
      setPendingJump(null);
      return;
    }
    if (msgQ.hasNextPage) {
      if (!msgQ.isFetchingNextPage) msgQ.fetchNextPage();
    } else if (!msgQ.isFetching) {
      setPendingJump(null);
      toast("Сообщение не попадает под текущие фильтры", "info");
    }
  }, [pendingJump, items, msgQ.hasNextPage, msgQ.isFetchingNextPage, msgQ.isFetching,
      msgQ.fetchNextPage, toast]);

  useEffect(() => {
    if (flashId === null) return;
    const t = setTimeout(() => setFlashId(null), 1800);
    return () => clearTimeout(t);
  }, [flashId]);

  // Сцену могли убрать (в том числе отменой) — фильтр по ней иначе просто
  // перестал бы что-либо ограничивать, и это выглядело бы как поломка.
  useEffect(() => {
    if (!sceneFilter || !scenesQ.data) return;
    if (!scenesQ.data.some((sc) => sc.id === sceneFilter)) setSceneFilter(0);
  }, [sceneFilter, scenesQ.data]);

  const setRoleOf = useCallback((id: number, value: Role) => {
    call(() => api.updateMessage(id, { role: value }));
  }, [call]);

  // --- Горячие клавиши ---
  useEffect(() => {
    function onKey(e: KeyboardEvent) {
      const target = e.target as HTMLElement;
      const typing = /^(INPUT|TEXTAREA|SELECT)$/.test(target.tagName) || target.isContentEditable;
      const mod = e.ctrlKey || e.metaKey;

      if (mod && e.key.toLowerCase() === "z" && !typing) {
        e.preventDefault();
        e.shiftKey ? redo() : undo();
        return;
      }
      if (mod && e.key.toLowerCase() === "y" && !typing) { e.preventDefault(); redo(); return; }
      if (mod && e.key.toLowerCase() === "f") {
        e.preventDefault(); searchRef.current?.focus(); searchRef.current?.select(); return;
      }
      if (mod && e.key.toLowerCase() === "h") { e.preventDefault(); setTools("split"); return; }
      if (typing) return;

      const index = items.findIndex((m) => m.id === focusId);
      const move = (delta: number) => {
        const next = items[Math.max(0, Math.min(items.length - 1, index + delta))];
        if (next) {
          setFocusId(next.id);
          document.getElementById(`msg-${next.id}`)?.scrollIntoView({ block: "nearest" });
        }
      };
      // 1-4 — роль строки под фокусом (или всех выделенных): быстрая правка,
      // когда автоопределение промахнулось на паре реплик.
      const roleKeys: Role[] = ["speech", "action", "narration", "ooc"];
      if (/^[1-4]$/.test(e.key)) {
        const value = roleKeys[Number(e.key) - 1];
        if (selected.size > 0) {
          e.preventDefault();
          call(() => api.bulkSet(runId, [...selected], { role: value }), "Роль проставлена");
          return;
        }
        if (focusId !== null) { e.preventDefault(); setRoleOf(focusId, value); return; }
      }
      if (e.key === "0" && focusId !== null) { e.preventDefault(); setRoleOf(focusId, ""); return; }

      if (e.key === "j" || e.key === "ArrowDown") { e.preventDefault(); move(index < 0 ? 0 : 1); }
      else if (e.key === "k" || e.key === "ArrowUp") { e.preventDefault(); move(index < 0 ? 0 : -1); }
      else if (e.key === " " && focusId !== null) { e.preventDefault(); toggleRow(focusId); }
      else if (e.key === "Escape") { setSelected(new Set()); }
    }
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [items, focusId, selected, undo, redo, call, runId, setRoleOf]);

  const filtersActive = activeAuthors.size > 0 || !!q || !!role || !!chat
    || !!after || !!before || sceneFilter > 0;

  /** Сцена, в которую попадает сообщение: последняя начавшаяся не позже него. */
  const sceneOf = useCallback((m: Message): Scene | undefined => {
    let found: Scene | undefined;
    for (const s of scenesQ.data ?? []) {
      if (s.seq <= m.seq) found = s;
    }
    return found;
  }, [scenesQ.data]);

  // --- Контекстное меню ---
  const menuItems = useMemo<MenuItem[]>(() => {
    if (!menu) return [];
    const { msg, sel } = menu;
    const index = items.findIndex((m) => m.id === msg.id);
    const prev = index > 0 ? items[index - 1] : undefined;
    const next = index >= 0 && index < items.length - 1 ? items[index + 1] : undefined;
    const canCut = !!sel && sel.start < msg.content.length && sel.text.trim().length > 0;

    return [
      {
        label: canCut ? `Вырезать выделенное («${short(sel!.text)}»)` : "Вырезать выделенное",
        icon: "✂", disabled: !canCut, hint: "ПКМ по выделению",
        onClick: () => sel && cutSelection(msg, sel),
      },
      {
        label: "Разделить автоматически", icon: "⑂",
        disabled: !msg.content.includes("\n"),
        onClick: () => call(() => api.splitAuto(msg.id, { mode: "smart" }), "Разделено"),
      },
      {
        label: "Разделить по строкам", icon: "≡",
        disabled: !msg.content.includes("\n"),
        onClick: () => call(() => api.splitAuto(msg.id, { mode: "lines" }), "Разделено"),
      },
      {
        label: "Разбор с настройками…", icon: "⚙",
        onClick: () => setTools("split"),
      },
      {
        label: "Разметить формы строк…", icon: "🎨",
        hint: "или выделите текст мышью",
        onClick: () => setTools("styles"),
      },
      { sep: true },
      {
        label: "Показать в контексте", icon: "🔎",
        disabled: !filtersActive,
        hint: filtersActive ? undefined : "фильтров нет",
        onClick: () => showInContext(msg.id),
      },
      {
        label: sceneFilter === sceneOf(msg)?.id
          ? "Снять фильтр по сцене"
          : `Только сцена «${short(sceneOf(msg)?.title ?? "", 20)}»`,
        icon: "🎞", disabled: !sceneOf(msg),
        onClick: () => setSceneFilter(
          sceneFilter === sceneOf(msg)?.id ? 0 : (sceneOf(msg)?.id ?? 0)),
      },
      { sep: true },
      {
        label: "Вставить сообщение выше", icon: "↑＋",
        onClick: () => insertNear(msg, "before"),
      },
      {
        label: "Вставить сообщение ниже", icon: "↓＋",
        onClick: () => insertNear(msg, "after"),
      },
      {
        label: "Дублировать", icon: "⧉",
        onClick: () => call(() => api.duplicateMessage(msg.id), "Дублировано"),
      },
      { sep: true },
      {
        label: "Объединить с предыдущим", icon: "⤒", disabled: !prev,
        onClick: () => mergeWith(prev!, msg),
      },
      {
        label: "Объединить со следующим", icon: "⤓", disabled: !next,
        onClick: () => mergeWith(msg, next!),
      },
      {
        label: `Объединить выделенные (${selected.size})`, icon: "⇶",
        disabled: selected.size < 2, onClick: mergeSelected,
      },
      { sep: true },
      {
        label: selected.size > 1
          ? `Сменить персонажа у выделенных (${selected.size})…`
          : "Сменить персонажа…",
        icon: "👤", hint: selected.size > 1 ? undefined : "или двойной клик по имени",
        onClick: () => selected.size > 1
          ? askAuthor([...selected], msg.author)
          : askAuthor([msg.id], msg.author),
      },
      {
        label: "Роль", choices: [
          ...(Object.keys(ROLE_LABELS) as Exclude<Role, "">[]).map((r) => ({
            label: `${ROLE_ICONS[r]} ${ROLE_LABELS[r]}`,
            active: msg.role === r,
            onClick: () => call(() => api.updateMessage(msg.id, { role: r })),
          })),
          { label: "—", active: !msg.role, onClick: () => call(() => api.updateMessage(msg.id, { role: "" })) },
        ],
      },
      {
        label: msg.scene_title ? `Сцена: «${short(msg.scene_title)}»` : "Начать сцену здесь…",
        icon: "🎬",
        onClick: () => setDialog({
          kind: "prompt", title: "Заголовок сцены",
          label: "Сцена начинается с этого сообщения",
          initial: msg.scene_title, confirm: "Сохранить",
          run: (v) => call(() => api.updateMessage(msg.id, { scene_title: v }), "Сцена отмечена"),
        }),
      },
      ...(msg.scene_title ? [{
        label: "Убрать начало сцены", icon: "🚫",
        onClick: () => call(() => api.updateMessage(msg.id, { scene_title: "" }), "Сцена снята"),
      } as MenuItem] : []),
      { sep: true },
      {
        label: msg.hidden ? "Вернуть в экспорт" : "Скрыть из экспорта", icon: msg.hidden ? "👁" : "🚫",
        onClick: () => call(
          () => api.updateMessage(msg.id, { hidden: !msg.hidden }),
          msg.hidden ? "Возвращено" : "Скрыто (лог сохранён)",
        ),
      },
      // Двигаем относительно видимого соседа, а не соседа по всему прогону:
      // при активном фильтре иначе казалось бы, что кнопка не работает.
      { label: "Переместить выше", icon: "▲", disabled: !prev,
        onClick: () => call(() => api.moveMessage(msg.id, { before_id: prev!.id })) },
      { label: "Переместить ниже", icon: "▼", disabled: !next,
        onClick: () => call(() => api.moveMessage(msg.id, { after_id: next!.id })) },
      { sep: true },
      { label: "Копировать текст", icon: "⧉",
        onClick: () => navigator.clipboard?.writeText(msg.content) },
      {
        label: selected.size > 1 ? `Удалить выделенные (${selected.size})` : "Удалить сообщение",
        icon: "🗑", danger: true,
        onClick: () => setDialog({
          kind: "confirm", title: "Удаление",
          message: selected.size > 1
            ? `Удалить выделенные сообщения (${selected.size})?`
            : "Удалить это сообщение?",
          label: "Удалить",
          run: () => selected.size > 1
            ? call(async () => {
                const r = await api.bulkDelete(runId, { ids: [...selected] });
                setSelected(new Set());
                return r;
              }, "Удалено")
            : call(() => api.deleteMessage(msg.id), "Удалено"),
        }),
      },
    ];
  }, [menu, items, selected, call, runId, cutSelection, insertNear, mergeSelected,
      mergeWith, askAuthor, filtersActive, sceneFilter, sceneOf, showInContext]);

  const runTitle = runQ.data?.title || runId.slice(0, 8);
  const params = runQ.data?.params as { output_format?: string } | undefined;
  const defaultFormat = (params?.output_format === "txt" ? "txt" : "obsidian") as ExportFormat;
  const scope = useCallback(
    (useSelection: boolean): ScopedPayload =>
      useSelection ? { ids: [...selected] } : { filters },
    [selected, filters],
  );

  return (
    <div className="stack">
      <div className="row wrap">
        <Link to="/runs" className="btn ghost sm">← Прогоны</Link>
        <h1 style={{ margin: 0 }}>{runTitle}</h1>
        <span className="badge run">{total} из {runQ.data?.message_count ?? 0}</span>
        <div className="right row wrap">
          <button className="btn sm" disabled={!historyQ.data?.undo_label} onClick={undo}
                  title={historyQ.data?.undo_label ? `Отменить: ${historyQ.data.undo_label} (Ctrl+Z)` : "Отменять нечего"}>
            ↶
          </button>
          <button className="btn sm" disabled={!historyQ.data?.redo_label} onClick={redo}
                  title={historyQ.data?.redo_label ? `Повторить: ${historyQ.data.redo_label} (Ctrl+Shift+Z)` : "Повторять нечего"}>
            ↷
          </button>
          <button className="btn sm" onClick={() => setTools("split")} title="Ctrl+H">
            🛠 Инструменты
          </button>
          <AuditChips audit={auditQ.data} onOpen={setTools} />
          <button className={`btn sm ${storyOpen ? "primary" : ""}`}
                  onClick={() => setStoryOpen((v) => !v)}>📖 Предпросмотр</button>
          <ExportButtons runId={runId} />
          <button className="btn primary sm" onClick={() => setUploadOpen(true)}>☁ В Nextcloud</button>
        </div>
      </div>

      {/* --- Фильтры --- */}
      <div className="card">
        <div className="filters">
          <label className="field">Поиск по тексту <span className="hint">Ctrl+F</span>
            <span className="input-row">
              <input ref={searchRef} className="input" value={q}
                     placeholder={qRegex ? "регулярка…" : "подстрока…"}
                     onChange={(e) => setQ(e.target.value)} />
              <button className={`btn sm ${qRegex ? "primary" : "ghost"}`}
                      title="Искать регулярным выражением"
                      onClick={() => setQRegex((v) => !v)}>.*</button>
            </span>
          </label>
          <label className="field">Роль
            <select className="input" value={role} onChange={(e) => setRole(e.target.value)}>
              <option value="">— любая —</option>
              {(Object.keys(ROLE_LABELS) as Exclude<Role, "">[]).map((r) => (
                <option key={r} value={r}>{ROLE_ICONS[r]} {ROLE_LABELS[r]}</option>
              ))}
            </select>
          </label>
          {(chatsQ.data?.length ?? 0) > 1 && (
            <label className="field">Канал
              <select className="input" value={chat} onChange={(e) => setChat(e.target.value)}>
                <option value="">— все —</option>
                {chatsQ.data?.map((c) => (
                  <option key={c.chat_name} value={c.chat_name}>{c.chat_name} ({c.count})</option>
                ))}
              </select>
            </label>
          )}
          <label className="field">С <span className="hint">ISO</span>
            <input className="input" value={after} placeholder="2026-01-01"
                   onChange={(e) => setAfter(e.target.value)} />
          </label>
          <label className="field">По <span className="hint">ISO</span>
            <input className="input" value={before} placeholder="2026-07-01"
                   onChange={(e) => setBefore(e.target.value)} />
          </label>
          <label className="switch" style={{ paddingBottom: 6 }}>
            <input type="checkbox" checked={showHidden}
                   onChange={(e) => setShowHidden(e.target.checked)} />
            скрытые
          </label>
          <button className="btn sm" onClick={resetFilters}>Сброс</button>
          <button className={`btn sm ${charsOpen ? "" : "ghost"}`}
                  onClick={() => setCharsOpen((v) => !v)}>👥 Персонажи</button>
        </div>

        {sceneFilter > 0 && (
          <div className="toolbar" style={{ marginTop: 10 }}>
            <span className="muted small">Сцена:</span>
            <button className="badge run chip" onClick={() => setSceneFilter(0)}>
              🎞 {scenesQ.data?.find((sc) => sc.id === sceneFilter)?.title ?? sceneFilter} ✕
            </button>
          </div>
        )}

        {activeAuthors.size > 0 && (
          <div className="toolbar" style={{ marginTop: 10 }}>
            <span className="muted small">Фильтр по персонажам:</span>
            {[...activeAuthors].map((name) => (
              <button key={name} className="badge run chip"
                      onClick={() => toggleAuthorFilter(name, true)}>{name} ✕</button>
            ))}
          </div>
        )}

        {selected.size > 0 && (
          <div className="toolbar" style={{ marginTop: 10 }}>
            <span className="muted small">Выбрано {selected.size}:</span>
            <button className="btn sm" disabled={selected.size < 2} onClick={mergeSelected}>⇶ Объединить</button>
            <button className="btn sm" title="Приписать выделенные сообщения другому персонажу"
                    onClick={() => askAuthor([...selected],
                      items.find((m) => selected.has(m.id))?.author ?? "")}>
              👤 Персонаж
            </button>
            {(Object.keys(ROLE_LABELS) as Exclude<Role, "">[]).map((r) => (
              <button key={r} className="btn sm" title={`Роль: ${ROLE_LABELS[r]}`}
                      onClick={() => call(() => api.bulkSet(runId, [...selected], { role: r }), "Роль проставлена")}>
                {ROLE_ICONS[r]}
              </button>
            ))}
            <button className="btn sm"
                    onClick={() => call(() => api.bulkSet(runId, [...selected], { hidden: true }), "Скрыто")}>
              🚫 Скрыть
            </button>
            <button className="btn sm"
                    onClick={() => call(() => api.bulkSet(runId, [...selected], { hidden: false }), "Возвращено")}>
              👁 Вернуть
            </button>
            <button className="btn sm danger" onClick={() => setDialog({
              kind: "confirm", title: "Удаление",
              message: `Удалить выделенные сообщения (${selected.size})?`, label: "Удалить",
              run: () => call(async () => {
                const r = await api.bulkDelete(runId, { ids: [...selected] });
                setSelected(new Set());
                return r;
              }, "Удалено"),
            })}>🗑 Удалить</button>
            <button className="btn sm ghost" onClick={() => setSelected(new Set())}>снять выделение</button>
          </div>
        )}
      </div>

      {/* --- Рабочая область --- */}
      <div className={`workbench${charsOpen ? "" : " no-chars"}${storyOpen ? " with-story" : ""}`}>
        {charsOpen && (
          <div className="stack">
            <ScenesNav scenes={scenesQ.data ?? []} currentId={focusId} onJump={jumpTo}
              activeScene={sceneFilter}
              onFilter={(sc) => setSceneFilter(sc ? sc.id : 0)}
              onRename={(sc: Scene) => setDialog({
                kind: "prompt", title: "Заголовок сцены", label: "Новое название",
                initial: sc.title, confirm: "Сохранить",
                run: (v) => call(() => api.updateMessage(sc.id, { scene_title: v }), "Сцена переименована"),
              })}
              onClear={(sc: Scene) => call(
                () => api.updateMessage(sc.id, { scene_title: "" }), "Сцена снята")} />
          <CharactersPanel
            authors={authorsQ.data ?? []}
            active={activeAuthors}
            onToggleActive={toggleAuthorFilter}
            onClear={() => setActiveAuthors(new Set())}
            onRename={(name) => setDialog({
              kind: "prompt", title: "Переименование персонажа",
              label: `Новое имя для «${name}»`, initial: name, confirm: "Переименовать",
              run: (to) => call(() => api.renameAuthor(runId, name, to), "Переименовано"),
            })}
            onMerge={(names) => setDialog({
              kind: "prompt", title: "Слияние персонажей",
              label: `Свести ${names.length} написаний к одному имени`,
              initial: names[0], confirm: "Слить",
              run: (to) => call(() => api.mergeAuthors(runId, names, to), "Персонажи слиты"),
            })}
            onDeleteMessages={(names) => setDialog({
              kind: "confirm", title: "Удаление реплик",
              message: `Удалить все сообщения персонажей: ${names.join(", ")}?`,
              label: "Удалить",
              run: () => names.forEach((n) => call(() => api.bulkDelete(runId, { author: n }), "Удалено")),
            })}
          />
          </div>
        )}

        <div className="table-wrap">
          <table className="log-table">
            <thead>
              <tr>
                <th style={{ width: 28 }}>
                  <input type="checkbox" checked={allShownSelected} onChange={toggleAllShown} />
                </th>
                <th onClick={() => setSortCol("seq")} title="Порядок повествования">#{arrow("seq")}</th>
                <th onClick={() => setSortCol("chat")}>Чат{arrow("chat")}</th>
                <th onClick={() => setSortCol("ts")}>Дата-время{arrow("ts")}</th>
                <th onClick={() => setSortCol("sender")}
                    title="Кто отправил сообщение в Discord">Отправитель{arrow("sender")}</th>
                <th onClick={() => setSortCol("author")}>Автор{arrow("author")}</th>
                <th>Сообщение</th>
                <th></th>
              </tr>
            </thead>
            <tbody>
              {items.map((m, i) => (
                <Row key={m.id} m={m} index={i}
                     daySeparator={dayChanged(items[i - 1], m) && sort !== "author"}
                     selected={selected.has(m.id)} focused={focusId === m.id}
                     flash={flashId === m.id} nicks={nicks}
                     autoEdit={autoEditId === m.id} onAutoEditDone={clearAutoEdit}
                     onToggle={() => toggleRow(m.id)}
                     onFocus={() => setFocusId(m.id)}
                     onSave={(patch) => call(() => api.updateMessage(m.id, patch))}
                     onInsertAfter={() => insertNear(m, "after")}
                     onMenu={(at, sel) => setMenu({ at, msg: m, sel })}
                     onPaint={(at, sel) => setPaint({ at, msg: m, sel })} />
              ))}
              {items.length === 0 && !msgQ.isLoading && (
                <tr><td colSpan={8} className="empty">Ничего не найдено под текущими фильтрами.</td></tr>
              )}
            </tbody>
          </table>
          {rule && (
            <div className="paint-bar">
              <span>
                Понял: в форме <span className="sig">{rule.label}</span> —{" "}
                <span className="sig">{KIND_LABELS[rule.kind]}</span> это{" "}
                <b>{ROLE_LABELS[rule.role]}</b>
              </span>
              <span className="muted">Такая же форма ещё у {rule.matches - 1} строк</span>
              <span className="right row">
                <button className="btn sm primary" onClick={applyRule}>
                  Применить ко всем
                </button>
                <button className="btn sm ghost" onClick={() => setRule(null)}>
                  Только здесь
                </button>
              </span>
            </div>
          )}
          <div ref={sentinel} className="sentinel">
            {msgQ.isFetchingNextPage && <span className="spinner" />}
            {!msgQ.hasNextPage && items.length > 0 && (
              <span className="muted small">Показаны все {total}</span>
            )}
          </div>
        </div>

        {storyOpen && (
          <StoryPane runId={runId} format={storyFormat} onFormat={setStoryFormat}
                     onClose={() => setStoryOpen(false)} />
        )}
      </div>

      {menu && <ContextMenu at={menu.at} items={menuItems} onClose={() => setMenu(null)} />}
      {paint && (
        <PaintPalette at={paint.at}
                      onPick={(role) => paintSelection(paint.msg, paint.sel, role)}
                      onClose={() => setPaint(null)} />
      )}
      {tools && (
        <ToolsModal runId={runId} scope={scope} selectedCount={selected.size}
                    authors={authorsQ.data ?? []} initialTab={tools}
                    onDone={(msg) => { toast(msg, "ok"); invalidate(); }}
                    onClose={() => setTools(null)} />
      )}
      {uploadOpen && <UploadModal runId={runId} defaultFormat={defaultFormat}
                                  onClose={() => setUploadOpen(false)} />}
      {dialog?.kind === "confirm" && (
        <ConfirmModal title={dialog.title} message={dialog.message} confirmLabel={dialog.label}
                      onConfirm={dialog.run} onClose={() => setDialog(null)} />
      )}
      {dialog?.kind === "prompt" && (
        <PromptModal title={dialog.title} label={dialog.label} initial={dialog.initial}
                     confirmLabel={dialog.confirm} options={dialog.options} onSubmit={dialog.run}
                     onClose={() => setDialog(null)} />
      )}
    </div>
  );
}

// ---- Строка таблицы с инлайн-правкой, ролью и разделителями ----
function Row({ m, index, daySeparator, selected, focused, flash, nicks, autoEdit, onAutoEditDone,
               onToggle, onFocus, onSave, onInsertAfter, onMenu, onPaint }: {
  m: Message;
  index: number;
  daySeparator: boolean;
  selected: boolean;
  focused: boolean;
  flash: boolean;
  /** id Discord → ник: подставляем, когда у старого прогона ник не сохранён. */
  nicks: Record<string, string>;
  /** Открыть поле ввода сразу при появлении строки (только что вставленное сообщение). */
  autoEdit: boolean;
  onAutoEditDone: () => void;
  onToggle: () => void;
  onFocus: () => void;
  onSave: (patch: { author?: string; content?: string }) => void;
  onInsertAfter: () => void;
  onMenu: (at: MenuPosition, sel: Offsets | null) => void;
  /** Выделили текст мышью — показать палитру ролей у курсора. */
  onPaint: (at: PaintPoint, sel: Offsets) => void;
}) {
  const [editAuthor, setEditAuthor] = useState<string | null>(null);
  const [editContent, setEditContent] = useState<string | null>(null);

  useEffect(() => {
    if (!autoEdit) return;
    setEditContent(m.content);
    onAutoEditDone();
  }, [autoEdit, m.content, onAutoEditDone]);

  const dt = useMemo(() => new Date(m.ts), [m.ts]);
  const senderId = m.sender_id || m.author_id;
  const senderNick = m.sender || nicks[senderId] || "";

  const classes = [
    selected ? "row-selected" : "",
    focused ? "row-focused" : "",
    m.hidden ? "row-hidden" : "",
    flash ? "row-flash" : "",
    m.role ? `role-${m.role}` : "",
  ].filter(Boolean).join(" ");

  return (
    <>
      {daySeparator && (
        <tr className="day-row"><td colSpan={8}>{dt.toLocaleDateString()}</td></tr>
      )}
      {m.scene_title && (
        <tr className="scene-row">
          <td colSpan={8}><span className="scene-mark">🎬</span> {m.scene_title}</td>
        </tr>
      )}
      <tr id={`msg-${m.id}`} className={classes} onClick={onFocus}>
        <td>
          <input type="checkbox" checked={selected} onChange={onToggle} />
        </td>
        <td className="seq faint">{index + 1}</td>
        <td className="chat">{m.chat_name}</td>
        <td className="ts">{dt.toLocaleString()}</td>
        <td className="sender" title={senderId ? `ID ${senderId}` : "отправитель неизвестен"}>
          {senderNick
            ? <span className="sender-nick">{senderNick}</span>
            : <span className="faint mono">{senderId || "—"}</span>}
          {senderId && <span className="sender-id mono">{senderId}</span>}
        </td>
        <td className="author" onDoubleClick={() => setEditAuthor(m.author)}>
          {editAuthor === null ? (
            <>
              {m.role && <span className="role-dot" title={ROLE_LABELS[m.role]}>{ROLE_ICONS[m.role]}</span>}
              {m.author}
            </>
          ) : (
            <input className="cell-edit" autoFocus value={editAuthor}
                   onChange={(e) => setEditAuthor(e.target.value)}
                   onBlur={() => {
                     if (editAuthor !== m.author) onSave({ author: editAuthor });
                     setEditAuthor(null);
                   }}
                   onKeyDown={(e) => {
                     if (e.key === "Enter") (e.target as HTMLInputElement).blur();
                     if (e.key === "Escape") setEditAuthor(null);
                   }} />
          )}
        </td>
        <td className="msg">
          {editContent === null ? (
            <div className={`msg-text${m.content ? "" : " msg-empty"}`}
                 onClick={() => { if (!m.content) setEditContent(""); }}
                 onDoubleClick={() => setEditContent(m.content)}
                 onMouseUp={(e) => {
                   const sel = selectionOffsets(e.currentTarget);
                   if (sel) onPaint({ x: e.clientX, y: e.clientY }, sel);
                 }}
                 onContextMenu={(e) => {
                   e.preventDefault();
                   onFocus();
                   onMenu({ x: e.clientX, y: e.clientY }, selectionOffsets(e.currentTarget));
                 }}>
              {m.content || "пусто — нажмите, чтобы ввести текст"}
            </div>
          ) : (
            <textarea className="cell-edit" autoFocus
                      rows={Math.max(3, Math.min(12, editContent.split("\n").length + 1))}
                      value={editContent}
                      onChange={(e) => setEditContent(e.target.value)}
                      onBlur={() => {
                        if (editContent !== m.content) onSave({ content: editContent });
                        setEditContent(null);
                      }}
                      onKeyDown={(e) => {
                        if (e.key === "Escape") setEditContent(null);
                        if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) {
                          (e.target as HTMLTextAreaElement).blur();
                        }
                      }} />
          )}
        </td>
        <td className="actions">
          <button className="btn sm ghost row-add" title="Вставить сообщение ниже"
                  onClick={onInsertAfter}>＋</button>
          <button className="btn sm ghost" title="Действия (или правая кнопка по тексту)"
                  onClick={(e) => {
                    const r = (e.currentTarget as HTMLElement).getBoundingClientRect();
                    onFocus();
                    onMenu({ x: r.left, y: r.bottom }, null);
                  }}>⋯</button>
        </td>
      </tr>
    </>
  );
}

// ---- Кнопки экспорта (скачивание файла) ----
function ExportButtons({ runId }: { runId: string }) {
  const fmts: { f: ExportFormat; label: string; title: string }[] = [
    { f: "story", label: "📖", title: "Повествование (.md): сцены, действия курсивом, без меток времени" },
    { f: "obsidian", label: ".md", title: "Obsidian: вики-ссылки на персонажей" },
    { f: "txt", label: ".txt", title: "Плоский лог" },
    { f: "csv", label: ".csv", title: "Таблица" },
    { f: "json", label: ".json", title: "JSON" },
  ];
  return (
    <span className="row" title="Скачать текущее состояние (после правок)">
      <span className="muted small">Экспорт:</span>
      {fmts.map(({ f, label, title }) => (
        <a key={f} className="btn sm" href={api.exportUrl(runId, f)} title={title}>{label}</a>
      ))}
    </span>
  );
}

// ---- «Что стоит проверить»: подсказки по состоянию лога ----
function AuditChips({ audit, onOpen }: {
  audit: Audit | undefined;
  onOpen: (tab: ToolsTab) => void;
}) {
  if (!audit) return null;
  const chips: { key: ToolsTab; n: number; label: string; title: string }[] = ([
    { key: "split", n: audit.splittable, label: "делится",
      title: "Сообщений, которые разбор ещё может разрезать" },
    { key: "merge", n: audit.mergeable, label: "склеить",
      title: "Подряд идущих сообщений одного персонажа с одной ролью" },
    { key: "roles", n: audit.no_role, label: "без роли",
      title: "Сообщений без проставленной роли" },
    { key: "mentions", n: audit.unresolved_mentions, label: "@?",
      title: "Упоминаний, для которых не задан ник Discord" },
  ] as { key: ToolsTab; n: number; label: string; title: string }[]).filter((c) => c.n > 0);

  if (chips.length === 0) {
    return <span className="badge ok" title="Разбирать и склеивать больше нечего">✓ разобрано</span>;
  }
  return (
    <span className="row" title="Что в логе ещё стоит посмотреть">
      {chips.map((c) => (
        <button key={c.key} className="badge warn chip" title={c.title}
                onClick={() => onOpen(c.key)}>{c.n} {c.label}</button>
      ))}
    </span>
  );
}

function dayChanged(prev: Message | undefined, cur: Message): boolean {
  if (!prev) return false;
  return new Date(prev.ts).toDateString() !== new Date(cur.ts).toDateString();
}

function short(text: string, limit = 28): string {
  const flat = text.replace(/\s+/g, " ").trim();
  return flat.length > limit ? `${flat.slice(0, limit)}…` : flat;
}
