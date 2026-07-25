// Палитра ролей, всплывающая у выделенного текста.
//
// Выделил кусок сообщения мышью — ткнул роль: кусок становится отдельным
// постом с этой ролью. Это разрез и простановка роли одним движением, а не
// две операции подряд, как раньше.

import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { ROLE_LABELS, type Role } from "../types";

export interface PaintPoint {
  x: number;
  y: number;
}

const ORDER: Exclude<Role, "">[] = ["speech", "action", "narration", "ooc"];

export default function PaintPalette({ at, onPick, onClose }: {
  at: PaintPoint;
  onPick: (role: Exclude<Role, "">) => void;
  onClose: () => void;
}) {
  const ref = useRef<HTMLDivElement>(null);
  const [pos, setPos] = useState(at);

  useLayoutEffect(() => {
    const el = ref.current;
    if (!el) return;
    const { width, height } = el.getBoundingClientRect();
    setPos({
      x: Math.max(8, Math.min(at.x - width / 2, window.innerWidth - width - 8)),
      // Над выделением, а если сверху не помещается — под ним.
      y: at.y - height - 8 < 8 ? at.y + 18 : at.y - height - 8,
    });
  }, [at.x, at.y]);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => { if (e.key === "Escape") onClose(); };
    // Клик мимо палитры снимает выделение — значит, и красить уже нечего.
    const onDown = (e: MouseEvent) => {
      if (!ref.current?.contains(e.target as Node)) onClose();
    };
    document.addEventListener("keydown", onKey);
    document.addEventListener("mousedown", onDown);
    return () => {
      document.removeEventListener("keydown", onKey);
      document.removeEventListener("mousedown", onDown);
    };
  }, [onClose]);

  return (
    <div ref={ref} className="paint-palette" style={{ left: pos.x, top: pos.y }}
         // Выделение сбрасывается по mousedown, поэтому гасим его до того,
         // как браузер успеет снять выделение с текста под палитрой.
         onMouseDown={(e) => e.preventDefault()}>
      {ORDER.map((role) => (
        <button key={role} className={`paint-btn ${role}`} title={`Пометить как «${ROLE_LABELS[role]}»`}
                onClick={() => onPick(role)}>
          {ROLE_LABELS[role]}
        </button>
      ))}
    </div>
  );
}
