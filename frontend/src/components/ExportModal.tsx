// Экспорт: что выгружаем (весь прогон / выбранные сцены / выделенные строки /
// то, что сейчас под фильтром) и в каком виде. Предпросмотр показывает ровно
// тот документ, который уйдёт в файл, — чтобы не скачивать вслепую.

import { useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { api, type ExportPayload, type ScopedPayload } from "../api";
import Modal from "../ui/Modal";
import { useToast } from "../ui/toast";
import { EXPORT_FORMATS, type ExportFormat, type Scene } from "../types";

type ScopeKind = "run" | "scenes" | "selection" | "filter";

const FORMAT_KEY = "discrapp.export.format";

/** Имя файла из названия прогона: без слэшей и прочего, что ломает сохранение. */
function slug(title: string): string {
  const clean = title.replace(/[\\/:*?"<>|]+/g, " ").replace(/\s+/g, " ").trim();
  return (clean || "scrape").slice(0, 80);
}

export default function ExportModal({
  runId, runTitle, scenes, initialScenes, initialFormat, selectedIds, filters,
  filtersActive, onClose,
}: {
  runId: string;
  runTitle: string;
  scenes: Scene[];
  /** Сцены, отмеченные до открытия окна (кнопка экспорта у сцены). */
  initialScenes: number[];
  initialFormat: ExportFormat;
  selectedIds: number[];
  filters: ScopedPayload["filters"];
  filtersActive: boolean;
  onClose: () => void;
}) {
  const toast = useToast();
  // Формат помним между вызовами: обычно выгружают одно и то же снова и снова.
  const [format, setFormat] = useState<ExportFormat>(() => {
    const saved = localStorage.getItem(FORMAT_KEY) as ExportFormat | null;
    return EXPORT_FORMATS.some((x) => x.f === saved) ? saved! : initialFormat;
  });
  const [kind, setKind] = useState<ScopeKind>(
    initialScenes.length ? "scenes" : selectedIds.length ? "selection" : "run");
  const [picked, setPicked] = useState<Set<number>>(new Set(initialScenes));
  const [busy, setBusy] = useState(false);
  const [name, setName] = useState(slug(runTitle));
  const [destDir, setDestDir] = useState("");
  const [share, setShare] = useState(true);
  const [link, setLink] = useState<string | null>(null);

  const info = EXPORT_FORMATS.find((x) => x.f === format)!;

  const payload = useMemo<ExportPayload>(() => {
    if (kind === "scenes") return { format, scenes: [...picked] };
    if (kind === "selection") return { format, ids: selectedIds };
    if (kind === "filter") return { format, filters };
    return { format };
  }, [format, kind, picked, selectedIds, filters]);

  // Пустая выборка сцен вернула бы пустой документ — предпросмотр и не запускаем.
  const empty = kind === "scenes" ? picked.size === 0
    : kind === "selection" ? selectedIds.length === 0 : false;

  const previewQ = useQuery({
    queryKey: ["export-preview", runId, payload],
    queryFn: () => api.previewExport(runId, payload),
    enabled: !empty,
  });

  const filename = `${slug(name)}${info.ext}`;

  async function download() {
    setBusy(true);
    try {
      await api.download(runId, payload, filename);
      toast(`Скачано: ${filename}`, "ok");
    } catch (e) {
      toast((e as Error).message, "err");
    } finally {
      setBusy(false);
    }
  }

  async function upload() {
    setBusy(true);
    try {
      const r = await api.upload(runId, {
        ...payload, filename: slug(name), dest_dir: destDir, share,
      });
      setLink(r.link || null);
      toast("Залито в Nextcloud", "ok");
    } catch (e) {
      toast((e as Error).message, "err");
    } finally {
      setBusy(false);
    }
  }

  const scopes: { k: ScopeKind; label: string; hint: string; off?: boolean }[] = [
    { k: "run", label: "Весь прогон", hint: "Все строки лога по порядку" },
    { k: "scenes", label: `Выбранные сцены${picked.size ? ` (${picked.size})` : ""}`,
      hint: "Отметьте сцены ниже", off: scenes.length === 0 },
    { k: "selection", label: `Выделенные строки (${selectedIds.length})`,
      hint: "Отмеченные галочками в таблице", off: selectedIds.length === 0 },
    { k: "filter", label: "Текущий фильтр", hint: "Всё, что сейчас в таблице",
      off: !filtersActive },
  ];

  return (
    <Modal title="Экспорт" wide xwide onClose={onClose} foot={
      <>
        <span className="muted small">
          {empty ? "Нечего выгружать" : previewQ.data ? `Строк: ${previewQ.data.rows}` : ""}
        </span>
        <span className="right row">
          <button className="btn ghost" disabled={busy || empty} onClick={upload}>
            ☁ В Nextcloud
          </button>
          <button className="btn primary" disabled={busy || empty} onClick={download}>
            {busy ? <span className="spinner" /> : `⤓ Скачать ${info.ext}`}
          </button>
        </span>
      </>
    }>
      <div className="export-grid">
        <div className="stack">
          <div className="field">Формат
            <div className="row wrap">
              {EXPORT_FORMATS.map((x) => (
                <button key={x.f} title={x.hint}
                        className={`btn sm ${format === x.f ? "primary" : "ghost"}`}
                        onClick={() => {
                          setFormat(x.f);
                          localStorage.setItem(FORMAT_KEY, x.f);
                        }}>{x.label}</button>
              ))}
            </div>
            <p className="hint" style={{ marginTop: 6 }}>{info.hint}</p>
          </div>

          <div className="field">Что выгружаем
            <div className="row wrap">
              {scopes.map((s) => (
                <button key={s.k} title={s.off ? "Недоступно: нечего выбирать" : s.hint}
                        disabled={s.off}
                        className={`btn sm ${kind === s.k ? "primary" : "ghost"}`}
                        onClick={() => setKind(s.k)}>{s.label}</button>
              ))}
            </div>
          </div>

          {kind === "scenes" && (
            <div className="field">
              <span className="row">
                Сцены
                <span className="right row">
                  <button className="btn ghost sm"
                          onClick={() => setPicked(new Set(scenes.map((s) => s.id)))}>Все</button>
                  <button className="btn ghost sm"
                          onClick={() => setPicked(new Set())}>Ни одной</button>
                </span>
              </span>
              <ol className="export-scenes">
                {scenes.map((s, i) => (
                  <li key={s.id}>
                    <label className="switch">
                      <input type="checkbox" checked={picked.has(s.id)}
                             onChange={(e) => setPicked((prev) => {
                               const next = new Set(prev);
                               if (e.target.checked) next.add(s.id); else next.delete(s.id);
                               return next;
                             })} />
                      <span><span className="muted">{i + 1}.</span> {s.title}</span>
                    </label>
                  </li>
                ))}
              </ol>
              <p className="hint">
                Сцена — все сообщения от её начала до начала следующей.
                Порядок в файле всегда повествовательный, как в таблице.
              </p>
            </div>
          )}

          <label className="field">Имя файла <span className="hint">без расширения</span>
            <input className="input" value={name} onChange={(e) => setName(e.target.value)} />
            <span className="hint">Будет сохранено как {filename}</span>
          </label>

          <details>
            <summary className="muted small">Настройки заливки в Nextcloud</summary>
            <div className="stack" style={{ marginTop: 8 }}>
              <label className="field">Папка <span className="hint">пусто = по умолчанию</span>
                <input className="input" value={destDir} placeholder="discord-scrapes"
                       onChange={(e) => setDestDir(e.target.value)} />
              </label>
              <label className="switch">
                <input type="checkbox" checked={share}
                       onChange={(e) => setShare(e.target.checked)} />
                <span>Публичная ссылка</span>
              </label>
              {link && (
                <div className="small">
                  Ссылка: <a href={link} target="_blank" rel="noreferrer">{link}</a>
                </div>
              )}
            </div>
          </details>
        </div>

        <div className="export-preview">
          <div className="muted small">Предпросмотр</div>
          {empty && <div className="empty small">Выберите, что выгружать.</div>}
          {!empty && previewQ.isLoading && <div className="empty"><span className="spinner" /></div>}
          {!empty && previewQ.isError && (
            <div className="empty small">{(previewQ.error as Error).message}</div>
          )}
          {!empty && previewQ.data && (
            info.readable
              ? <pre className="export-text">{previewQ.data.text.slice(0, 20000)}</pre>
              : <div className="empty small">
                  {info.label}: {previewQ.data.rows} строк, {previewQ.data.text.length} символов.
                  Формат не предназначен для чтения глазами — просто скачайте файл.
                </div>
          )}
        </div>
      </div>
    </Modal>
  );
}
