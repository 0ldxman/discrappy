// Тонкий клиент REST API discrapp. Все ответы — JSON, ошибки → Error(detail).

import type {
  Audit,
  AuthorCount,
  Channel,
  ChatCount,
  DiffPreview,
  ExportFormat,
  Guild,
  History,
  MarkupRole,
  MentionItem,
  Message,
  MessagePage,
  PublicConfig,
  Role,
  RunPrefs,
  RunSummary,
  Scene,
  SplitPreview,
  SplitPreviewItem,
  StyleItem,
  StyleRule,
} from "./types";

/** Ответ на мазок: что получилось и какое правило из него вывелось. */
export interface PaintResult {
  items: Message[];
  /** null, если выделение не легло на границы куска — обобщать не из чего. */
  rule: { sig: StyleRule["sig"]; kind: string; role: string; label: string } | null;
  matches: number;
}

async function req<T>(url: string, init?: RequestInit): Promise<T> {
  const res = await fetch(url, {
    headers: init?.body ? { "Content-Type": "application/json" } : undefined,
    ...init,
  });
  if (!res.ok) {
    let detail = res.statusText;
    try {
      const body = await res.json();
      detail = body.detail ?? detail;
    } catch {
      /* тело не JSON — оставляем statusText */
    }
    throw new Error(detail);
  }
  if (res.status === 204) return undefined as T;
  return res.json() as Promise<T>;
}

export const api = {
  // --- Настройки ---
  getConfig: () => req<PublicConfig>("/api/config"),
  saveConfig: (patch: Record<string, unknown>) =>
    req<PublicConfig>("/api/config", { method: "POST", body: JSON.stringify(patch) }),

  // --- Discord ---
  getGuilds: () => req<Guild[]>("/api/guilds"),
  getChannels: (guildId?: string) =>
    req<Channel[]>(`/api/channels${guildId ? `?guild_id=${encodeURIComponent(guildId)}` : ""}`),

  // --- Nextcloud ---
  getFolders: (path = "") =>
    req<{ path: string; folders: string[] }>(`/api/folders?path=${encodeURIComponent(path)}`),

  // --- Скрэппинг ---
  startScrape: (params: Record<string, unknown>) =>
    req<{ job_id: string }>("/api/scrape", { method: "POST", body: JSON.stringify(params) }),
  stopScrape: (jobId: string) =>
    req<{ stopping: boolean }>(`/api/scrape/${jobId}/stop`, { method: "POST" }),
  preview: (payload: Record<string, unknown>) =>
    req<PreviewResult>("/api/preview", { method: "POST", body: JSON.stringify(payload) }),

  // --- Прогоны и таблица-лог ---
  getRuns: () => req<RunSummary[]>("/api/runs"),
  getRun: (runId: string) => req<RunSummary>(`/api/runs/${runId}`),
  deleteRun: (runId: string) => req<{ deleted: boolean }>(`/api/runs/${runId}`, { method: "DELETE" }),

  getMessages: (runId: string, params: MessageQuery) => {
    const qs = new URLSearchParams();
    Object.entries(params).forEach(([k, v]) => {
      if (v === undefined || v === null || v === "") return;
      // Имена персонажей разделяем переводом строки: запятая может быть в имени.
      qs.set(k, Array.isArray(v) ? v.join("\n") : String(v));
    });
    return req<MessagePage>(`/api/runs/${runId}/messages?${qs.toString()}`);
  },
  getAuthors: (runId: string) => req<AuthorCount[]>(`/api/runs/${runId}/authors`),
  getChats: (runId: string) => req<ChatCount[]>(`/api/runs/${runId}/chats`),
  getScenes: (runId: string) => req<Scene[]>(`/api/runs/${runId}/scenes`),

  updateMessage: (msgId: number, patch: MessagePatch) =>
    req<{ updated: boolean }>(`/api/messages/${msgId}`, {
      method: "PATCH",
      body: JSON.stringify(patch),
    }),
  deleteMessage: (msgId: number) =>
    req<{ deleted: boolean }>(`/api/messages/${msgId}`, { method: "DELETE" }),
  bulkDelete: (runId: string, payload: { ids?: number[]; author?: string }) =>
    req<{ deleted: number }>(`/api/runs/${runId}/messages/delete`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  renameAuthor: (runId: string, from: string, to: string) =>
    req<{ updated: number }>(`/api/runs/${runId}/rename-author`, {
      method: "POST",
      body: JSON.stringify({ from, to }),
    }),
  mergeAuthors: (runId: string, sources: string[], target: string) =>
    req<{ updated: number }>(`/api/runs/${runId}/merge-authors`, {
      method: "POST",
      body: JSON.stringify({ sources, target }),
    }),

  // --- Разрезание, вставка, порядок ---
  splitAtSelection: (msgId: number, start: number, end: number, extractAuthor = true) =>
    req<{ items: Message[] }>(`/api/messages/${msgId}/split`, {
      method: "POST",
      body: JSON.stringify({ start, end, extract_author: extractAuthor }),
    }),
  splitAuto: (msgId: number, options: SplitOptions) =>
    req<{ items: Message[] }>(`/api/messages/${msgId}/split-auto`, {
      method: "POST",
      body: JSON.stringify(options),
    }),
  insertMessage: (runId: string, payload: {
    after_id?: number; before_id?: number; author?: string; content?: string; role?: Role;
  }) =>
    req<Message>(`/api/runs/${runId}/messages`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  mergeMessages: (runId: string, ids: number[], separator = "\n") =>
    req<Message>(`/api/runs/${runId}/messages/merge`, {
      method: "POST",
      body: JSON.stringify({ ids, separator }),
    }),
  moveMessage: (msgId: number, payload: {
    direction?: "up" | "down"; after_id?: number; before_id?: number;
  }) =>
    req<{ moved: boolean }>(`/api/messages/${msgId}/move`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  duplicateMessage: (msgId: number) =>
    req<Message>(`/api/messages/${msgId}/duplicate`, { method: "POST" }),
  bulkSet: (runId: string, ids: number[], fields: { role?: Role; hidden?: boolean; author?: string }) =>
    req<{ changed: number }>(`/api/runs/${runId}/messages/set`, {
      method: "POST",
      body: JSON.stringify({ ids, ...fields }),
    }),

  // --- Массовые операции над текстом (preview:true — только показать) ---
  replace: (runId: string, payload: ScopedPayload & {
    find: string; replace: string; regex?: boolean; case?: boolean; preview?: boolean;
  }) =>
    req<DiffPreview & { changed: number }>(`/api/runs/${runId}/replace`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  cleanup: (runId: string, payload: ScopedPayload & { ops: string[]; preview?: boolean }) =>
    req<DiffPreview & { changed: number }>(`/api/runs/${runId}/cleanup`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  autoSplit: (runId: string, payload: ScopedPayload & SplitOptions & { preview?: boolean }) =>
    req<SplitPreview & { changed: number }>(`/api/runs/${runId}/auto-split`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  detectRoles: (runId: string, payload: ScopedPayload & {
    overwrite?: boolean; preview?: boolean;
  }) =>
    req<DiffPreview & { changed: number }>(`/api/runs/${runId}/detect-roles`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),

  reparse: (runId: string, payload: ScopedPayload & SplitOptions & { preview?: boolean }) =>
    req<SplitPreview & { changed: number }>(`/api/runs/${runId}/reparse`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  invertRoles: (runId: string, payload: ScopedPayload & { preview?: boolean }) =>
    req<{ changed: number }>(`/api/runs/${runId}/invert-roles`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  mergeRuns: (runId: string, payload: ScopedPayload & {
    same_role?: boolean; separator?: string; preview?: boolean;
  }) =>
    req<DiffPreview & { changed: number }>(`/api/runs/${runId}/merge-runs`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  renameAuthorsRegex: (runId: string, payload: {
    find: string; replace: string; case?: boolean; preview?: boolean;
  }) =>
    req<DiffPreview & { changed: number }>(`/api/runs/${runId}/rename-authors-regex`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),

  // --- Разбор: настройки и площадка для проверки ---
  getPrefs: (runId: string) => req<RunPrefs>(`/api/runs/${runId}/prefs`),
  savePrefs: (runId: string, patch: Partial<RunPrefs>) =>
    req<RunPrefs>(`/api/runs/${runId}/prefs`, {
      method: "PATCH",
      body: JSON.stringify(patch),
    }),
  getMentions: (runId: string) =>
    req<{ items: MentionItem[]; unresolved: number }>(`/api/runs/${runId}/mentions`),
  getAudit: (runId: string) => req<Audit>(`/api/runs/${runId}/audit`),

  // --- Стили: группы строк по форме и правила для них ---
  getStyles: (runId: string) =>
    req<{ items: StyleItem[]; assigned: number; lines: number }>(
      `/api/runs/${runId}/styles`),
  /** Пустой `roles` стирает правило — форма возвращается к автоопределению. */
  setStyle: (runId: string, payload: StyleRule & { preview?: boolean }) =>
    req<DiffPreview & { label: string }>(`/api/runs/${runId}/styles`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  /** Мазок: кусок становится отдельным постом с ролью, из формы выводится правило. */
  paint: (msgId: number, payload: { start: number; end: number; role: Exclude<Role, ""> }) =>
    req<PaintResult>(`/api/messages/${msgId}/paint`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),

  previewSplit: (msgId: number, payload: SplitOptions) =>
    req<SplitPreviewItem>(`/api/messages/${msgId}/preview-split`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  previewText: (runId: string, payload: SplitOptions & { text: string; author?: string }) =>
    req<{ parts: SplitPreviewItem["parts"] }>(`/api/runs/${runId}/preview-text`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),

  // --- Отмена правок ---
  undo: (runId: string) =>
    req<{ label: string }>(`/api/runs/${runId}/undo`, { method: "POST" }),
  redo: (runId: string) =>
    req<{ label: string }>(`/api/runs/${runId}/redo`, { method: "POST" }),
  getHistory: (runId: string) => req<History>(`/api/runs/${runId}/history`),

  // --- Экспорт ---
  getDocument: (runId: string, format: ExportFormat = "story", scenes?: number[]) =>
    req<{ format: string; text: string }>(
      `/api/runs/${runId}/document?format=${format}`
        + (scenes?.length ? `&scenes=${scenes.join(",")}` : ""),
    ),
  exportUrl: (runId: string, format: ExportFormat) =>
    `/api/runs/${runId}/export?format=${format}`,
  previewExport: (runId: string, payload: ExportPayload) =>
    req<{ format: string; text: string; rows: number }>(
      `/api/runs/${runId}/export/preview`,
      { method: "POST", body: JSON.stringify(payload) },
    ),
  /** Скачивание с произвольной областью: POST → blob → «сохранить как». */
  download: async (runId: string, payload: ExportPayload, filename: string) => {
    const res = await fetch(`/api/runs/${runId}/export`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    if (!res.ok) {
      let detail = res.statusText;
      try {
        detail = (await res.json()).detail ?? detail;
      } catch {
        /* тело не JSON */
      }
      throw new Error(detail);
    }
    const url = URL.createObjectURL(await res.blob());
    const a = document.createElement("a");
    a.href = url;
    a.download = filename;
    a.click();
    URL.revokeObjectURL(url);
  },
  upload: (runId: string, payload: Record<string, unknown>) =>
    req<{ remote_path: string; link: string }>(`/api/runs/${runId}/upload`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),
};

/** Что и в каком объёме экспортируем: формат + область (сцены / строки / фильтры). */
export interface ExportPayload extends ScopedPayload {
  format: ExportFormat;
  scenes?: number[];
}

export interface MessageQuery {
  authors?: string[];
  after?: string;
  before?: string;
  q?: string;
  role?: string;
  hidden?: string; // "" — скрытые не показывать, "all" — все, "only" — только скрытые
  chat?: string;
  q_regex?: boolean;
  scene?: number; // id сообщения, открывающего сцену
  sort?: string;
  order?: string;
  limit?: number;
  offset?: number;
}

export interface MessagePatch {
  author?: string;
  content?: string;
  role?: Role;
  hidden?: boolean;
  scene_title?: string;
  note?: string;
}

export type SplitMode = "smart" | "lines" | "paragraphs";

/** Область действия массовой операции: явные строки либо текущие фильтры. */
export interface ScopedPayload {
  ids?: number[];
  filters?: {
    authors?: string[];
    q?: string;
    role?: string;
    chat?: string;
    after?: string;
    before?: string;
    hidden?: string;
    q_regex?: boolean;
    scene?: number;
  };
}

/** Настройки разбора, общие для разделения и предпросмотра. */
export interface SplitOptions {
  mode?: SplitMode;
  extract_author?: boolean;
  strong?: MarkupRole;
  em?: MarkupRole;
  plain?: MarkupRole;
  strip_markup?: boolean;
}

export interface PreviewItem {
  kind: string;
  ts: string;
  name: string;
  text: string;
  kept: boolean;
  reason: string;
  color?: number | null;
  has_thumbnail?: boolean;
  has_fields?: boolean;
}

export interface PreviewResult {
  total: number;
  kept: number;
  dropped: Record<string, number>;
  items: PreviewItem[];
}
