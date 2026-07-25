// Массовые операции над логом. Каждая сначала показывает предпросмотр
// «что изменится» и только потом применяется — одним шагом отмены.

import { useEffect, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { api, type ScopedPayload, type SplitMode, type SplitOptions } from "../api";
import Modal from "../ui/Modal";
import {
  DEFAULT_MARKUP, KIND_LABELS, ROLE_LABELS,
  type AuthorCount, type DiffPreview, type MarkupProfile, type MarkupRole,
  type Role, type SpanKind, type SplitPreview, type StyleItem,
} from "../types";

export type Tab =
  | "split" | "styles" | "merge" | "replace" | "rename" | "cleanup" | "roles" | "mentions";

const TABS: { key: Tab; label: string; icon: string }[] = [
  { key: "split", label: "Разбор", icon: "✂" },
  { key: "styles", label: "Стили", icon: "🎨" },
  { key: "merge", label: "Склейка", icon: "⇶" },
  { key: "replace", label: "Замена", icon: "⇄" },
  { key: "rename", label: "Имена", icon: "🏷" },
  { key: "cleanup", label: "Чистка", icon: "🧹" },
  { key: "roles", label: "Роли", icon: "🎭" },
  { key: "mentions", label: "Ники", icon: "@" },
];

const CLEANUP_OPS: { key: string; label: string }[] = [
  { key: "ooc", label: "убрать ((OOC)) в двойных скобках" },
  { key: "mentions", label: "упоминания <@id> → ник Discord (см. вкладку «Ники»)" },
  { key: "emoji", label: "убрать кастомные эмодзи <:name:id>" },
  { key: "markdown", label: "убрать markdown-разметку (* _ ~ ` ||)" },
  { key: "blank", label: "схлопнуть пустые строки" },
  { key: "spaces", label: "схлопнуть повторяющиеся пробелы" },
  { key: "dashes", label: "дефис в начале реплики → тире" },
];

const MARKUP_CHOICES: { value: MarkupRole; label: string }[] = [
  { value: "auto", label: "авто" },
  { value: "action", label: "действие" },
  { value: "speech", label: "речь" },
  { value: "narration", label: "нарратив" },
];

const SAMPLE = "**прислонив руку к горлу** - Уходим. Возьмём его позже.\n" +
  "—**Как думаешь, нычки тут были?**—*Пётр ехидно улыбнулся*";

/** Строка предпросмотра в общем для всех операций виде. */
interface PreviewRow {
  id: number;
  author: string;
  before: string;
  after: string[];
}

export default function ToolsModal({ runId, scope, selectedCount, authors,
                                     initialTab = "split", onDone, onClose }: {
  runId: string;
  /** Область действия: выделенные строки либо текущие фильтры таблицы. */
  scope: (useSelection: boolean) => ScopedPayload;
  selectedCount: number;
  authors: AuthorCount[];
  initialTab?: Tab;
  onDone: (message: string) => void;
  onClose: () => void;
}) {
  const [tab, setTab] = useState<Tab>(initialTab);
  const [useSelection, setUseSelection] = useState(selectedCount > 0);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [preview, setPreview] = useState<{ changed: number; rows: PreviewRow[] } | null>(null);

  // --- Настройки разбора ---
  const [profileFor, setProfileFor] = useState(""); // "" — весь прогон
  const [markup, setMarkup] = useState<MarkupProfile>(DEFAULT_MARKUP);
  const [splitMode, setSplitMode] = useState<SplitMode>("smart");
  const [extractAuthor, setExtractAuthor] = useState(true);
  const [sample, setSample] = useState(SAMPLE);
  const [reparse, setReparse] = useState(false);

  // --- Остальные вкладки ---
  const [find, setFind] = useState("");
  const [replaceWith, setReplaceWith] = useState("");
  const [regex, setRegex] = useState(false);
  const [matchCase, setMatchCase] = useState(false);
  const [ops, setOps] = useState<Set<string>>(new Set(["ooc", "blank", "spaces"]));
  const [overwriteRoles, setOverwriteRoles] = useState(false);
  const [sameRole, setSameRole] = useState(true);
  const [mentionEdits, setMentionEdits] = useState<Record<string, string>>({});

  const prefsQ = useQuery({ queryKey: ["prefs", runId], queryFn: () => api.getPrefs(runId) });
  const mentionsQ = useQuery({
    queryKey: ["mentions", runId], queryFn: () => api.getMentions(runId),
    enabled: tab === "mentions" || tab === "cleanup",
  });
  const stylesQ = useQuery({
    queryKey: ["styles", runId], queryFn: () => api.getStyles(runId),
    enabled: tab === "styles",
  });

  // Профиль показываем тот, что действует для выбранной области.
  useEffect(() => {
    if (!prefsQ.data) return;
    setMarkup(profileFor
      ? (prefsQ.data.author_markup[profileFor] ?? prefsQ.data.markup)
      : prefsQ.data.markup);
  }, [prefsQ.data, profileFor]);

  const sampleQ = useQuery({
    queryKey: ["preview-text", runId, sample, markup, splitMode, profileFor],
    queryFn: () => api.previewText(runId, {
      text: sample, author: profileFor, mode: splitMode,
      extract_author: extractAuthor, ...markup,
    }),
    enabled: tab === "split" && sample.trim().length > 0,
  });

  const splitOptions = (): SplitOptions => ({
    mode: splitMode, extract_author: extractAuthor, ...markup,
  });

  function payload(isPreview: boolean): ScopedPayload & Record<string, unknown> {
    return { ...scope(useSelection), preview: isPreview };
  }

  async function run(isPreview: boolean) {
    setBusy(true);
    setError("");
    try {
      if (tab === "split") {
        const call = reparse ? api.reparse : api.autoSplit;
        const r = await call(runId, { ...payload(isPreview), ...splitOptions() });
        finish(isPreview, r, (d: SplitPreview) => d.items.map((it) => ({
          id: it.id, author: it.author, before: it.before,
          after: it.parts.map(describePart),
        })));
      } else if (tab === "merge") {
        const r = await api.mergeRuns(runId, { ...payload(isPreview), same_role: sameRole });
        finish(isPreview, r, (d) => d.items.map((it) => ({
          id: it.id, author: it.author, before: `${it.hits} сообщений подряд`,
          after: [it.after],
        })));
      } else if (tab === "replace") {
        const r = await api.replace(runId, {
          ...payload(isPreview), find, replace: replaceWith, regex, case: matchCase,
        });
        finish(isPreview, r, (d) => d.items.map(toRow));
      } else if (tab === "rename") {
        const r = await api.renameAuthorsRegex(runId, {
          find, replace: replaceWith, case: matchCase, preview: isPreview,
        });
        finish(isPreview, r, (d) => d.items.map(toRow));
      } else if (tab === "cleanup") {
        const r = await api.cleanup(runId, { ...payload(isPreview), ops: [...ops] });
        finish(isPreview, r, (d) => d.items.map(toRow));
      } else if (tab === "roles") {
        const r = await api.detectRoles(runId, {
          ...payload(isPreview), overwrite: overwriteRoles, ...markup,
        });
        finish(isPreview, r, (d) => d.items.map((it) => ({
          id: it.id, author: it.author, before: it.before,
          after: [ROLE_LABELS[it.after as Exclude<Role, "">] ?? it.after],
        })));
      }
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }

  function finish<T extends { changed: number }>(
    isPreview: boolean, result: T, toRows: (r: T) => PreviewRow[],
  ) {
    if (isPreview) {
      setPreview({ changed: result.changed, rows: toRows(result) });
    } else {
      onDone(`${TABS.find((t) => t.key === tab)!.label}: затронуто ${result.changed}`);
      onClose();
    }
  }

  async function saveProfile() {
    setBusy(true);
    setError("");
    try {
      await api.savePrefs(runId, profileFor
        ? { author_markup: { ...(prefsQ.data?.author_markup ?? {}), [profileFor]: markup } }
        : { markup });
      await prefsQ.refetch();
      onDone(profileFor ? `Профиль «${profileFor}» сохранён` : "Профиль прогона сохранён");
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }

  async function saveMentions() {
    setBusy(true);
    try {
      await api.savePrefs(runId, { mentions: mentionEdits as Record<string, string> });
      await mentionsQ.refetch();
      setMentionEdits({});
      onDone("Ники сохранены");
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }

  async function invert() {
    setBusy(true);
    try {
      const r = await api.invertRoles(runId, scope(useSelection));
      onDone(`Роли перевёрнуты: ${r.changed}`);
      onClose();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }

  /**
   * Назначает роль виду куска у одной формы строки — и сразу перебирает ею
   * прогон. Пустая роль стирает правило: форма возвращается к автоопределению.
   */
  async function setStyleRole(item: StyleItem, kind: SpanKind, role: Role) {
    setBusy(true);
    try {
      const roles = { ...item.roles };
      if (role) roles[kind] = role;
      else delete roles[kind];
      const r = await api.setStyle(runId, { sig: item.sig, roles });
      await Promise.all([stylesQ.refetch(), prefsQ.refetch()]);
      onDone(role
        ? `«${KIND_LABELS[kind]}» в форме ${r.label} → ${ROLE_LABELS[role]}: ${r.changed}`
        : `Правило снято: ${r.label}`);
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }

  const canRun = tab === "replace" || tab === "rename" ? find.length > 0
    : tab === "cleanup" ? ops.size > 0
    : tab !== "mentions" && tab !== "styles";
  const resetPreview = () => setPreview(null);

  return (
    <Modal wide title="Инструменты обработки" onClose={onClose} foot={
      <>
        {preview && (
          <span className="muted small" style={{ marginRight: "auto" }}>
            Изменится: <b>{preview.changed}</b>
          </span>
        )}
        <button className="btn ghost" onClick={onClose}>Закрыть</button>
        {tab === "styles" ? null : tab === "mentions" ? (
          <button className="btn primary" disabled={busy || !Object.keys(mentionEdits).length}
                  onClick={saveMentions}>Сохранить ники</button>
        ) : (
          <>
            <button className="btn" disabled={busy || !canRun} onClick={() => run(true)}>
              {busy ? <span className="spinner" /> : "👁"} Предпросмотр
            </button>
            <button className="btn primary" disabled={busy || !canRun || preview?.changed === 0}
                    onClick={() => run(false)}>Применить</button>
          </>
        )}
      </>
    }>
      <div className="tabs">
        {TABS.map((t) => (
          <button key={t.key} className={`tab${tab === t.key ? " on" : ""}`}
                  onClick={() => { setTab(t.key); resetPreview(); setError(""); }}>
            {t.icon} {t.label}
          </button>
        ))}
      </div>

      {tab !== "mentions" && tab !== "rename" && tab !== "styles" && (
        <div className="scope-pick">
          <span className="muted small">Область:</span>
          <button className={`btn sm ${!useSelection ? "primary" : "ghost"}`}
                  onClick={() => { setUseSelection(false); resetPreview(); }}>
            всё под текущими фильтрами
          </button>
          <button className={`btn sm ${useSelection ? "primary" : "ghost"}`}
                  disabled={selectedCount === 0}
                  onClick={() => { setUseSelection(true); resetPreview(); }}>
            выделенные ({selectedCount})
          </button>
        </div>
      )}

      {tab === "split" && (
        <div className="stack">
          <p className="muted small">
            Разносит склеенные посты по отдельным строкам лога — и там, где действие
            и реплика разделены переводом строки, и там, где они в одной строке
            разделены только разметкой.
          </p>

          <div className="row wrap">
            {([["smart", "по разметке"], ["lines", "по строкам"],
               ["paragraphs", "по абзацам"]] as [SplitMode, string][]).map(([m, label]) => (
              <button key={m} className={`btn sm ${splitMode === m ? "primary" : "ghost"}`}
                      onClick={() => { setSplitMode(m); resetPreview(); }}>{label}</button>
            ))}
          </div>

          <fieldset>
            <legend>Что означает разметка</legend>
            <div className="row wrap" style={{ marginBottom: 10 }}>
              <span className="muted small">Профиль для:</span>
              <select className="input" style={{ width: "auto" }} value={profileFor}
                      onChange={(e) => { setProfileFor(e.target.value); resetPreview(); }}>
                <option value="">всего прогона</option>
                {authors.map((a) => (
                  <option key={a.author} value={a.author}>
                    {a.author}{prefsQ.data?.author_markup[a.author] ? " ✓" : ""}
                  </option>
                ))}
              </select>
              <button className="btn sm" disabled={busy} onClick={saveProfile}>Сохранить профиль</button>
            </div>
            <MarkupRow label="***жирный курсив*** / ___то же___" value={markup.strongem}
                       onChange={(v) => { setMarkup((m) => ({ ...m, strongem: v })); resetPreview(); }} />
            <MarkupRow label="**жирное**" value={markup.strong}
                       onChange={(v) => { setMarkup((m) => ({ ...m, strong: v })); resetPreview(); }} />
            <MarkupRow label="*курсив* / _курсив_" value={markup.em}
                       onChange={(v) => { setMarkup((m) => ({ ...m, em: v })); resetPreview(); }} />
            <MarkupRow label="обычный текст" value={markup.plain}
                       onChange={(v) => { setMarkup((m) => ({ ...m, plain: v })); resetPreview(); }} />
            <p className="hint" style={{ marginTop: 8 }}>
              «Авто» решает по составу сообщения. <b>***</b> — всегда нарратив: это
              уровень выше жирного, им обычно отделяют обстановку, а не чьё-то
              действие. Речь занимает голый текст, если он есть, — тогда разметка
              идёт под действие; если голого текста нет, речь забирает старший из
              оставшихся уровней (поэтому в «<b>**</b>реплика<b>**</b>{" "}
              <b>*</b>действие<b>*</b>» жирное это речь). Профиль персонажа
              перебивает общий, а правила со вкладки «Стили» — оба.
            </p>
          </fieldset>

          <label className="switch">
            <input type="checkbox" checked={markup.strip_markup}
                   onChange={(e) => { setMarkup((m) => ({ ...m, strip_markup: e.target.checked })); resetPreview(); }} />
            срезать разметку — роль её заменяет
          </label>
          <label className="switch">
            <input type="checkbox" checked={extractAuthor}
                   onChange={(e) => { setExtractAuthor(e.target.checked); resetPreview(); }} />
            вытаскивать имя из «(Имя) - текст» и убирать префикс
          </label>
          <label className="switch">
            <input type="checkbox" checked={reparse}
                   onChange={(e) => { setReparse(e.target.checked); resetPreview(); }} />
            повторный разбор — переставить роли и у уже разрезанных
          </label>
          {reparse && (
            <p className="hint">
              Роль не трогается там, где в тексте не осталось признаков: у
              разрезанного куска разметка уже срезана, и «нарратив» означал бы не
              вывод, а незнание.
            </p>
          )}

          <fieldset>
            <legend>Проверить на своём тексте</legend>
            <textarea className="input" rows={3} value={sample}
                      onChange={(e) => setSample(e.target.value)} />
            <div className="preview-box" style={{ marginTop: 8, borderTop: "none", paddingTop: 0 }}>
              {sampleQ.data?.parts.map((p, i: number) => (
                <div key={i} className="diff-after">{describePart(p)}</div>
              ))}
              {sampleQ.isError && (
                <div className="muted small">{(sampleQ.error as Error).message}</div>
              )}
            </div>
          </fieldset>
        </div>
      )}

      {tab === "styles" && (
        <div className="stack">
          <p className="muted small">
            Строки, сгруппированные по <b>форме</b>: какие уровни разметки в них есть,
            стоит ли рядом голый текст, есть ли имя в скобках или тире. Разметив форму
            один раз, вы размечаете все такие строки прогона — кем бы они ни были
            написаны. Это надёжнее профиля персонажа: один игрок ведёт нескольких,
            а форма видна всегда.
          </p>
          {stylesQ.isLoading && <span className="spinner" />}
          {stylesQ.data && (
            <>
              <div className="muted small">
                Форм: <b>{stylesQ.data.items.length}</b> на {stylesQ.data.lines} строк,
                размечено <b>{stylesQ.data.assigned}</b>
              </div>
              {stylesQ.data.items.map((item) => (
                <div key={item.label + item.count} className="style-item">
                  <div className="style-head">
                    <span className="style-sig">{item.label}</span>
                    <span className="style-count">{item.count} строк</span>
                    {Object.keys(item.roles).length > 0 && (
                      <span className="badge ok">размечено</span>
                    )}
                  </div>
                  <div className="style-examples">
                    {item.examples.map((ex) => ex.text).join("\n")}
                  </div>
                  <div className="style-kinds">
                    {item.kinds.map((kind) => (
                      <label key={kind} className="style-kind">
                        <span className="style-sig">{KIND_LABELS[kind]}</span> →
                        <select className="input" disabled={busy}
                                value={item.roles[kind] ?? ""}
                                onChange={(e) => setStyleRole(item, kind, e.target.value as Role)}>
                          <option value="">авто</option>
                          {(Object.keys(ROLE_LABELS) as Exclude<Role, "">[]).map((r) => (
                            <option key={r} value={r}>{ROLE_LABELS[r]}</option>
                          ))}
                        </select>
                      </label>
                    ))}
                    {item.kinds.length === 0 && (
                      <span className="muted small">назначать нечего — форма без разметки</span>
                    )}
                  </div>
                </div>
              ))}
              {stylesQ.data.items.length === 0 && (
                <div className="empty">В логе нет строк — сначала соберите прогон.</div>
              )}
            </>
          )}
        </div>
      )}

      {tab === "merge" && (
        <div className="stack">
          <p className="muted small">
            Склеивает подряд идущие сообщения одного персонажа: реплики с репликами,
            действия с действиями. Начало сцены склейку прерывает.
          </p>
          <label className="switch">
            <input type="checkbox" checked={sameRole}
                   onChange={(e) => { setSameRole(e.target.checked); resetPreview(); }} />
            склеивать только одинаковые роли
          </label>
          {!sameRole && (
            <p className="hint">
              Без этого условия речь и действие одного персонажа слипнутся в один
              абзац — обычно это не то, что нужно.
            </p>
          )}
        </div>
      )}

      {(tab === "replace" || tab === "rename") && (
        <div className="stack">
          {tab === "rename" && (
            <p className="muted small">
              Переименование персонажей по маске — например, убрать скобки у всех
              имён сразу: найти <code>^\((.+)\)$</code>, заменить на <code>\1</code>.
            </p>
          )}
          <div className="fields">
            <label className="field">Найти
              <input className="input" value={find} autoFocus
                     onChange={(e) => { setFind(e.target.value); resetPreview(); }} />
            </label>
            <label className="field">Заменить на
              <input className="input" value={replaceWith}
                     onChange={(e) => { setReplaceWith(e.target.value); resetPreview(); }} />
            </label>
          </div>
          <div className="row wrap">
            {tab === "replace" && (
              <label className="switch">
                <input type="checkbox" checked={regex}
                       onChange={(e) => { setRegex(e.target.checked); resetPreview(); }} />
                регулярное выражение
              </label>
            )}
            <label className="switch">
              <input type="checkbox" checked={matchCase}
                     onChange={(e) => { setMatchCase(e.target.checked); resetPreview(); }} />
              учитывать регистр
            </label>
          </div>
          {(regex || tab === "rename") && (
            <p className="hint">В замене доступны группы: \1, \2 и т.д.</p>
          )}
        </div>
      )}

      {tab === "cleanup" && (
        <div className="stack">
          <div className="toggles">
            {CLEANUP_OPS.map((op) => (
              <label key={op.key} className="switch">
                <input type="checkbox" checked={ops.has(op.key)} onChange={() => {
                  setOps((s) => {
                    const n = new Set(s);
                    n.has(op.key) ? n.delete(op.key) : n.add(op.key);
                    return n;
                  });
                  resetPreview();
                }} />
                {op.label}
              </label>
            ))}
          </div>
          {ops.has("mentions") && (mentionsQ.data?.unresolved ?? 0) > 0 && (
            <p className="hint">
              Без ника {mentionsQ.data?.unresolved} упоминаний — они просто исчезнут.
              Заполни их на вкладке «Ники», иначе из текста пропадёт, к кому обращались.
            </p>
          )}
        </div>
      )}

      {tab === "roles" && (
        <div className="stack">
          <p className="muted small">
            Размечает реплики: речь, действие, нарратив, OOC. Роли влияют на формат
            «Повествование» при экспорте и на подсветку в таблице.
          </p>
          <label className="switch">
            <input type="checkbox" checked={overwriteRoles}
                   onChange={(e) => { setOverwriteRoles(e.target.checked); resetPreview(); }} />
            перезаписывать уже проставленные роли
          </label>
          <p className="hint">
            Даже с галочкой роль не меняется там, где в тексте не осталось признаков —
            иначе разбор понизил бы верную роль до нарратива.
          </p>
          <div className="row" style={{ marginTop: 6 }}>
            <button className="btn sm" disabled={busy} onClick={invert}>
              🔄 Перевернуть речь ⇄ действие
            </button>
            <span className="hint">когда конвенция угадана наоборот</span>
          </div>
        </div>
      )}

      {tab === "mentions" && (
        <div className="stack">
          <p className="muted small">
            Кого подставлять вместо <code>&lt;@id&gt;</code>. Ник Discord, а не имя
            персонажа: один игрок может вести нескольких, и привязка к персонажу была
            бы неверной в половине упоминаний.
          </p>
          {mentionsQ.data?.items.length === 0 && (
            <div className="empty small">Упоминаний в логе нет.</div>
          )}
          {mentionsQ.data?.items.map((m) => (
            <label key={m.id} className="field">
              <span className="row">
                <code className="mono small">{m.id}</code>
                <span className="muted small">· {m.count} упом.</span>
              </span>
              <input className="input" placeholder="ник Discord"
                     defaultValue={m.name}
                     onChange={(e) => setMentionEdits((s) => ({ ...s, [m.id]: e.target.value }))} />
            </label>
          ))}
        </div>
      )}

      {error && <p className="badge err" style={{ display: "block", padding: 8 }}>{error}</p>}

      {preview && (
        <div className="preview-box">
          <div className="row" style={{ marginBottom: 8 }}>
            <b>Предпросмотр</b>
            <span className="muted small">
              {preview.changed === 0 ? "изменений нет"
                : `показано ${preview.rows.length} из ${preview.changed}`}
            </span>
          </div>
          {preview.rows.map((row, i) => (
            <div key={`${row.id}-${i}`} className="diff">
              <div className="diff-author">{row.author}</div>
              <div className="diff-before">{row.before}</div>
              {row.after.map((line, j) => (
                <div key={j} className="diff-after">{line}</div>
              ))}
            </div>
          ))}
        </div>
      )}
    </Modal>
  );
}

function MarkupRow({ label, value, onChange }: {
  label: string; value: MarkupRole; onChange: (v: MarkupRole) => void;
}) {
  return (
    <div className="markup-row">
      <span className="markup-label mono">{label}</span>
      {MARKUP_CHOICES.map((c) => (
        <button key={c.value} className={`btn sm ${value === c.value ? "primary" : "ghost"}`}
                onClick={() => onChange(c.value)}>{c.label}</button>
      ))}
    </div>
  );
}

function describePart(p: { content: string; author: string; role: Role }): string {
  const role = p.role ? ROLE_LABELS[p.role as Exclude<Role, "">] ?? p.role : "—";
  return `(${p.author}) [${role}] ${p.content}`;
}

function toRow(item: DiffPreview["items"][number]): PreviewRow {
  return { id: item.id, author: item.author, before: item.before, after: [item.after] };
}
