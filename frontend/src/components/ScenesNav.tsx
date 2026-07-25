// Навигация по сценам: оглавление повествования. Клик — прыжок к сцене
// в таблице, стрелки — переход к предыдущей/следующей.

import { useMemo } from "react";
import type { Scene } from "../types";

export default function ScenesNav({ scenes, currentId, activeScene, onJump, onFilter,
                                    onRename, onClear, onExport }: {
  scenes: Scene[];
  /** id сообщения, на котором сейчас фокус — чтобы подсветить текущую сцену. */
  currentId: number | null;
  /** id сцены, по которой сейчас отфильтрована таблица (0 — фильтра нет). */
  activeScene: number;
  onJump: (messageId: number) => void;
  onFilter: (scene: Scene | null) => void;
  onRename: (scene: Scene) => void;
  onClear: (scene: Scene) => void;
  /** Открыть экспорт с этими сценами (пустой список — со всем прогоном). */
  onExport: (sceneIds: number[]) => void;
}) {
  // Текущая сцена — последняя, начавшаяся не позже строки под фокусом.
  const activeIndex = useMemo(() => {
    if (currentId === null) return -1;
    let index = -1;
    for (let i = 0; i < scenes.length; i++) {
      if (scenes[i].id <= currentId) index = i;
    }
    return index;
  }, [scenes, currentId]);

  if (scenes.length === 0) return null;

  return (
    <div className="card scenes">
      <div className="chars-head">
        <h2>Сцены <span className="muted small">{scenes.length}</span></h2>
        <span className="row">
          <button className="btn ghost sm" title="Экспорт по сценам: выбрать нужные"
                  onClick={() => onExport(scenes.map((s) => s.id))}>⤓</button>
          {activeScene > 0 && (
            <button className="btn ghost sm" title="Показать все сцены"
                    onClick={() => onFilter(null)}>✕</button>
          )}
          <button className="btn ghost sm" disabled={activeIndex <= 0}
                  title="Предыдущая сцена"
                  onClick={() => onJump(scenes[activeIndex - 1].id)}>↑</button>
          <button className="btn ghost sm" disabled={activeIndex >= scenes.length - 1}
                  title="Следующая сцена"
                  onClick={() => onJump(scenes[activeIndex + 1].id)}>↓</button>
        </span>
      </div>
      <ol className="scenes-list">
        {scenes.map((s, i) => (
          <li key={s.id}
              className={`scenes-item${i === activeIndex ? " on" : ""}`
                + (activeScene === s.id ? " filtered" : "")}>
            <button className="scenes-link" onClick={() => onJump(s.id)} title={s.title}>
              <span className="scenes-num">{i + 1}.</span> {s.title}
            </button>
            <span className="scenes-actions">
              <button className={`btn ghost sm${activeScene === s.id ? " primary" : ""}`}
                      title={activeScene === s.id
                        ? "Снять фильтр по сцене" : "Показать только сообщения этой сцены"}
                      onClick={() => onFilter(activeScene === s.id ? null : s)}>⧉</button>
              <button className="btn ghost sm" title="Экспортировать только эту сцену"
                      onClick={() => onExport([s.id])}>⤓</button>
              <button className="btn ghost sm" title="Переименовать сцену"
                      onClick={() => onRename(s)}>✎</button>
              <button className="btn ghost sm" title="Убрать начало сцены"
                      onClick={() => onClear(s)}>✕</button>
            </span>
          </li>
        ))}
      </ol>
      <p className="hint" style={{ marginTop: 8 }}>
        Сцена — все сообщения от её начала до начала следующей.
      </p>
    </div>
  );
}
