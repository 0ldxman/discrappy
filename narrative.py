"""
Текстовые эвристики для превращения лога в повествование.

Здесь только чистые функции над строками — ни БД, ни HTTP. Их используют
и разрезание сообщений, и массовые операции, и экспорт.

Материал, под который всё это затачивалось, — ролевые логи Discord, где один
пост Discord обычно содержит несколько «постов» повествования, разделённых
markdown-разметкой:

    **прислонив руку к горлу** - Уходим. Возьмём его позже.
    —**Как думаешь, нычки тут были?**—*Пётр ехидно улыбнулся*

Ключевое наблюдение: единого значения у разметки нет. В первой строке
`**жирное**` — это действие, во второй — прямая речь, и оба игрока правы.
Зато внутри одного сообщения игрок последователен, поэтому роль выводится
из того, какие маркеры в этом сообщении встретились вместе (см. _resolve_roles).
Когда эвристика всё же ошибается, её перебивает профиль разметки — общий на
прогон или отдельный для персонажа (MarkupProfile).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

# Роли реплик. Пустая строка — «не размечено».
ROLE_SPEECH = "speech"
ROLE_ACTION = "action"
ROLE_NARRATION = "narration"
ROLE_OOC = "ooc"
ROLES = (ROLE_SPEECH, ROLE_ACTION, ROLE_NARRATION, ROLE_OOC)

# Разметка вокруг куска текста: ***жирный курсив***, **жирный**, *курсив*,
# ___/__/_ то же подчёркиваниями, ~~зачёркнутый~~. Ленивый повтор — до парного
# закрытия; непарные маркеры просто не совпадут и останутся обычным текстом.
_SPAN = re.compile(r"(\*\*\*|\*\*|\*|___|__|_|~~)(.+?)\1", re.DOTALL)

# «(Имя) - текст», «[Имя]: текст», «(Ян)**под нос**» — имя вплотную к разметке.
_BRACKET_NAME = re.compile(
    r"^[ \t]*[\(\[\{][ \t]*(?P<name>[^()\[\]{}\n]{1,48}?)[ \t]*[\)\]\}][ \t]*[-—–:>]*[ \t]*",
)
# «Имя: текст» / «Имя — текст» без скобок. Опаснее (ловит «Он сказал: …»),
# поэтому применяется только к правдоподобным именам — см. _looks_like_name.
_BARE_NAME = re.compile(r"^[ \t]*(?P<name>[^\s:—\-][^:\n—]{0,46}?)[ \t]*[:—][ \t]+")

# Клей между кусками: « - », «—», «:», «»«». Срезается только на стыке с
# размеченным куском — в чисто текстовой строке тире значимо, это признак речи.
_SEP_HEAD = re.compile(r"^\s*[-—–:>»«]+\s*")
_SEP_TAIL = re.compile(r"\s*[-—–:>«»]+\s*$")

# Признаки прямой речи в неразмеченном тексте. Тире может идти и без пробела:
# «-А за бутылку Бурбона?» — это реплика, а не список.
_DASH_SPEECH = re.compile(r"^\s*[-—–]\s*\S")
_QUOTED = re.compile(r"[\"«“„].+?[\"»“”]", re.DOTALL)

_OOC_INLINE = re.compile(r"\(\((?:[^)]|\)(?!\)))*\)\)", re.DOTALL)
_MENTION_ID = re.compile(r"<[@#][!&]?(\d+)>")
_MENTION_BARE = re.compile(r"@everyone|@here")
_CUSTOM_EMOJI = re.compile(r"<a?:\w+:\d+>")
_MD_CHARS = re.compile(r"(\*{1,3}|_{1,3}|~~|`{1,3}|\|\|)")
_MULTI_BLANK = re.compile(r"\n{3,}")
_MULTI_SPACE = re.compile(r"[ \t]{2,}")


# ------------------------------ Профиль разметки -----------------------------

@dataclass
class MarkupProfile:
    """
    Чем считать размеченный кусок. "auto" — решать по составу сообщения.

    Ставится на прогон целиком и переопределяется для отдельного персонажа.
    Правила стиля (см. `signature`) перебивают профиль: форма строки — признак
    более надёжный, чем имя, потому что один игрок ведёт несколько персонажей.
    """

    strongem: str = "auto"  # ***жирный курсив***, ___то же подчёркиваниями___
    strong: str = "auto"    # **жирное**
    em: str = "auto"        # *курсив*, _курсив_
    plain: str = "auto"     # неразмеченный текст
    strip_markup: bool = True

    @classmethod
    def from_dict(cls, data: dict | None) -> "MarkupProfile":
        data = data or {}
        allowed = {"auto", *ROLES}
        def pick(key: str) -> str:
            value = str(data.get(key) or "auto").strip().lower()
            return value if value in allowed else "auto"
        return cls(strongem=pick("strongem"), strong=pick("strong"),
                   em=pick("em"), plain=pick("plain"),
                   strip_markup=bool(data.get("strip_markup", True)))

    def to_dict(self) -> dict:
        return {"strongem": self.strongem, "strong": self.strong, "em": self.em,
                "plain": self.plain, "strip_markup": self.strip_markup}


DEFAULT_PROFILE = MarkupProfile()


@dataclass
class Segment:
    """Кусок сообщения, ставший отдельным постом повествования."""

    text: str
    role: str
    author: str | None = None
    line: int = 0

    def as_dict(self) -> dict:
        return {"content": self.text, "role": self.role, "author": self.author}


@dataclass
class _Span:
    kind: str  # strongem | strong | em | plain
    text: str
    raw: str = field(default="")
    # С куска срезали клей на стыке с разметкой («**действие** - реплика»).
    # Само тире и есть признак речи, поэтому факт среза надо запомнить —
    # иначе к моменту определения роли от него не останется следа.
    glued: bool = field(default=False)


# Маркер → вид куска. Тройной маркер держим отдельно от двойного: в Discord
# это «жирный курсив», и игроки нередко отводят его под отстранённый голос —
# описание обстановки, а не чьё-то конкретное действие.
_MARKER_KINDS = {
    "***": "strongem", "___": "strongem",
    "**": "strong", "__": "strong",
    "*": "em", "_": "em", "~~": "em",
}
# Виды размеченных кусков от «сильного» к «слабому» — в этом порядке им
# раздаются роли, когда игрок различает несколько уровней.
_MARKED_KINDS = ("strongem", "strong", "em")


# ------------------------------- Имена -------------------------------------

def _looks_like_name(value: str) -> bool:
    """Правдоподобно ли, что строка — имя персонажа, а не начало фразы."""
    value = value.strip()
    if not value or len(value) > 48:
        return False
    words = value.split()
    if len(words) > 4:
        return False
    # Каждое слово начинается с заглавной (или это не буква — «X-7», «№2»).
    return all(not w[0].isalpha() or w[0].isupper() for w in words)


def extract_author(text: str, known: set[str] | frozenset[str] = frozenset()
                   ) -> tuple[str | None, str]:
    """
    Отделяет имя говорящего от начала реплики.

    → (имя | None, текст без префикса). Скобочная форма «(Имя) - …» берётся
    всегда; форма без скобок «Имя: …» — только если имя уже встречалось в
    прогоне (`known`) или выглядит именем.
    """
    if not text:
        return (None, text or "")

    m = _BRACKET_NAME.match(text)
    if m:
        name = m.group("name").strip()
        if name:
            return (name, text[m.end():].strip())

    m = _BARE_NAME.match(text)
    if m:
        name = m.group("name").strip()
        if name and (name.casefold() in {k.casefold() for k in known}
                     or _looks_like_name(name)):
            return (name, text[m.end():].strip())

    return (None, text.strip())


# ---------------------------- Разбор на куски --------------------------------

def _spans_of(line: str) -> list[_Span]:
    """Строка → чередование размеченных и обычных кусков, в исходном порядке."""
    spans: list[_Span] = []
    pos = 0
    for m in _SPAN.finditer(line):
        if m.start() > pos:
            chunk = line[pos:m.start()]
            spans.append(_Span("plain", chunk, chunk))
        kind = _MARKER_KINDS.get(m.group(1), "strong")
        spans.append(_Span(kind, m.group(2), m.group(0)))
        pos = m.end()
    if pos < len(line):
        spans.append(_Span("plain", line[pos:], line[pos:]))
    return spans


def _is_ooc(text: str) -> bool:
    t = text.strip()
    low = t.casefold()
    return ((t.startswith("((") and t.endswith("))"))
            or low.startswith(("//", "ooc:", "ооц:", "оос:")))


def _plain_role(text: str, *, has_author: bool, glued: bool = False) -> str:
    """Роль неразмеченного текста, когда подсказать нечему."""
    t = text.strip()
    if not t:
        return ROLE_NARRATION
    if glued or _DASH_SPEECH.match(t) or _QUOTED.search(t) or has_author:
        return ROLE_SPEECH
    return ROLE_NARRATION


def _has_bare_text(spans: list[_Span]) -> bool:
    """Есть ли среди кусков неразмеченный текст — не один только клей « - »."""
    for span in spans:
        if span.kind != "plain":
            continue
        rest = _SEP_TAIL.sub("", _SEP_HEAD.sub("", span.text)).strip()
        if rest:
            return True
    return False


def _auto_roles(spans: list[_Span]) -> dict[str, str]:
    """
    Догадка о том, что чем размечено, по составу одного сообщения.

    Принципы, по убыванию силы:

    1. `***` (тройной маркер) — всегда нарратив. Это «жирный курсив», уровень
       выше обычного жирного; кто до него дотянулся, обычно отделяет им
       отстранённый голос — обстановку, а не чьё-то конкретное действие.
    2. Речь занимает голый текст, если он есть; тогда остальная разметка идёт
       под действие, а старший из двух оставшихся уровней — под нарратив.
    3. Голого текста нет — речи жить негде, кроме разметки: её забирает
       старший из оставшихся уровней.
    """
    kinds = {s.kind for s in spans}
    present = [k for k in _MARKED_KINDS if k in kinds]
    roles: dict[str, str] = {}

    if not present:
        return {"plain": ""}  # решается по самому тексту

    bare = _has_bare_text(spans)
    rest = [k for k in present if k != "strongem"]
    if "strongem" in present:
        roles["strongem"] = ROLE_NARRATION

    if len(rest) >= 2:
        if not bare:
            roles[rest[0]] = ROLE_SPEECH
        else:
            # Нарратив мог уже уйти к ***; тогда обоим уровням остаётся действие.
            roles[rest[0]] = ROLE_ACTION if "strongem" in present else ROLE_NARRATION
        for kind in rest[1:]:
            roles[kind] = ROLE_ACTION
    elif rest:
        roles[rest[0]] = ROLE_ACTION

    if bare:
        # Разметка занята действием — значит, голый текст это речь. Если же
        # действия среди неё нет, решаем по самому тексту (тире, кавычки, имя).
        roles["plain"] = ROLE_SPEECH if ROLE_ACTION in roles.values() else ""
    else:
        roles["plain"] = ""
    return roles


def _resolve_roles(spans: list[_Span], profile: MarkupProfile, *,
                   has_author: bool, rule: dict[str, str] | None = None) -> dict[str, str]:
    """
    Что означает каждый вид куска в этом сообщении.

    Приоритет: правило стиля (размечено по форме строки) → профиль персонажа или
    прогона → догадка по составу. Правило выше профиля намеренно: форма строки
    надёжнее имени, потому что один игрок ведёт нескольких персонажей.
    """
    auto = _auto_roles(spans)
    override = {"strongem": profile.strongem, "strong": profile.strong,
                "em": profile.em, "plain": profile.plain}
    rule = rule or {}
    resolved = {}
    for kind in (*_MARKED_KINDS, "plain"):
        if rule.get(kind) in ROLES:
            resolved[kind] = rule[kind]
            continue
        forced = override[kind]
        resolved[kind] = forced if forced != "auto" else auto.get(kind, ROLE_ACTION)
    return resolved


def segment_line(line: str, *, known: set[str] | frozenset[str] = frozenset(),
                 profile: MarkupProfile = DEFAULT_PROFILE,
                 rules: dict[tuple, dict[str, str]] | None = None) -> list[Segment]:
    """Одна строка → список кусков с ролями (и именем, если оно было префиксом)."""
    if _is_ooc(line):
        # Проверяем до всего остального: «((текст))» иначе выглядит как имя в скобках.
        return [Segment(text=line.strip(), role=ROLE_OOC)]

    original = line
    author = None
    m = _BRACKET_NAME.match(line)
    if m:
        author = m.group("name").strip() or None
        line = line[m.end():]

    spans = _spans_of(line)
    if not spans:
        return []

    # Разделители между кусками — клей, а не текст.
    for i, span in enumerate(spans):
        if span.kind != "plain":
            continue
        if i > 0 and spans[i - 1].kind != "plain":
            stripped = _SEP_HEAD.sub("", span.text)
            span.glued = span.glued or stripped != span.text
            span.text = stripped
        if i + 1 < len(spans) and spans[i + 1].kind != "plain":
            span.text = _SEP_TAIL.sub("", span.text)
    spans = [s for s in spans if s.text.strip()]
    if not spans:
        return []

    # Ровно один неразмеченный кусок и никакого имени — обычная строка;
    # имя из «Имя: …» ищем только здесь, чтобы не резать разметку пополам.
    if author is None and len(spans) == 1 and spans[0].kind == "plain":
        author, spans[0].text = extract_author(spans[0].text, known)

    rule = (rules or {}).get(signature(original))
    roles = _resolve_roles(spans, profile, has_author=author is not None, rule=rule)
    out: list[Segment] = []
    for span in spans:
        text = (span.text if profile.strip_markup else span.raw).strip()
        if not text:
            continue
        if _is_ooc(span.text):
            role = ROLE_OOC
        else:
            role = roles[span.kind] or _plain_role(
                span.text, has_author=author is not None, glued=span.glued)
        out.append(Segment(text=text, role=role, author=author))
    return out


def segment_text(text: str, *, mode: str = "smart",
                 known: set[str] | frozenset[str] = frozenset(),
                 profile: MarkupProfile = DEFAULT_PROFILE,
                 rules: dict[tuple, dict[str, str]] | None = None) -> list[Segment]:
    """
    Сообщение → куски повествования.

      smart      — разбор с учётом разметки, в том числе внутри строки;
      lines      — одна строка = один кусок (разметка не режется);
      paragraphs — по пустым строкам.

    Соседние куски с одинаковой ролью и одним говорящим склеиваются обратно,
    чтобы длинная реплика не рассыпалась на строки.
    """
    text = (text or "").strip()
    if not text:
        return []

    if mode == "paragraphs":
        chunks = [p.strip() for p in re.split(r"\n[ \t]*\n", text) if p.strip()]
        return _merge([_whole(chunk, i, known, profile, rules) for i, chunk in enumerate(chunks)])

    lines = [ln.strip() for ln in text.split("\n") if ln.strip()]
    if mode == "lines":
        return _merge([_whole(line, i, known, profile, rules) for i, line in enumerate(lines)])

    segments: list[Segment] = []
    for i, line in enumerate(lines):
        for seg in segment_line(line, known=known, profile=profile, rules=rules):
            seg.line = i
            segments.append(seg)
    return _merge(segments)


def _whole(chunk: str, line: int, known, profile: MarkupProfile,
           rules: dict[tuple, dict[str, str]] | None = None) -> Segment:
    """Кусок целиком, без разрезания внутри — только определение роли и имени."""
    if _is_ooc(chunk):
        return Segment(text=chunk.strip(), role=ROLE_OOC, line=line)
    author, rest = extract_author(chunk, known)
    role = detect_role(chunk, profile=profile, rules=rules)
    text = (rest if author else chunk).strip()
    if profile.strip_markup:
        # Снимаем обрамление только если размечен весь кусок целиком: у
        # смешанного «**действие** - речь» разметка ещё несёт границу.
        text = strip_action_marks(text)
    return Segment(text=text, role=role, author=author, line=line)


def _merge(segments: list[Segment]) -> list[Segment]:
    out: list[Segment] = []
    for seg in segments:
        if not seg.text.strip():
            continue
        prev = out[-1] if out else None
        if prev and prev.role == seg.role and prev.author == seg.author:
            prev.text += ("\n" if seg.line != prev.line else " ") + seg.text
            prev.line = seg.line
        else:
            out.append(seg)
    return out


def detect_role(text: str, *, profile: MarkupProfile = DEFAULT_PROFILE,
                rules: dict[tuple, dict[str, str]] | None = None) -> str:
    """Роль сообщения целиком — по первому куску его разбора."""
    for line in (text or "").split("\n"):
        if not line.strip():
            continue
        parts = segment_line(line, profile=profile, rules=rules)
        if parts:
            return parts[0].role
    return ROLE_NARRATION


def is_informative(text: str) -> bool:
    """
    Есть ли в тексте, по чему вообще определять роль: разметка, префикс имени,
    тире реплики, кавычки, скобки OOC.

    Нужно, чтобы повторный разбор не понижал верную роль до нарратива: у уже
    разрезанного куска разметка срезана, и «нарратив» там означает не вывод,
    а отсутствие данных.
    """
    t = (text or "").strip()
    if not t:
        return False
    return bool(_SPAN.search(t) or _BRACKET_NAME.match(t) or _DASH_SPEECH.match(t)
                or _QUOTED.search(t) or _is_ooc(t))


# ------------------------------- Сигнатуры -----------------------------------
#
# Сигнатура — наблюдаемая ФОРМА строки: какие уровни разметки в ней есть, стоит
# ли рядом голый текст, есть ли имя в скобках, тире, кавычки. Ни автора, ни
# отправителя в ней нет намеренно: конвенция разметки — свойство текста, а не
# человека. Один игрок ведёт нескольких персонажей, у прокси-ботов отправитель
# вообще не наш; форма же видна всегда и одинакова у всех, кто пишет похоже.
#
# Строки с одинаковой сигнатурой размечаются одним правилом (см. `style_rules`
# в prefs): пользователь размечает форму один раз, и решение ложится на все
# такие строки прогона, кем бы они ни были написаны.

_SIG_MARKS = "marks"      # уровни разметки, через «|»
_SIG_BARE = "bare"        # рядом с разметкой есть голый текст
_SIG_NAME = "name"        # «(Имя) - …»
_SIG_DASH = "dash"        # тире реплики: "sp" с пробелом, "no" вплотную
_SIG_QUOTE = "quote"      # кавычки
_SIG_OOC = "ooc"

_KIND_MARKS = {"strongem": "***", "strong": "**", "em": "*"}


def signature(line: str) -> tuple:
    """Форма строки — ключ, по которому строки группируются в стили."""
    text = (line or "").strip()
    if not text:
        return ()
    if _is_ooc(text):
        return ((_SIG_OOC, "1"),)

    body = text
    has_name = bool(_BRACKET_NAME.match(body))
    if has_name:
        body = body[_BRACKET_NAME.match(body).end():]

    spans = _spans_of(body)
    kinds = {s.kind for s in spans}
    marks = "|".join(_KIND_MARKS[k] for k in _MARKED_KINDS if k in kinds)

    parts = [(_SIG_MARKS, marks or "—")]
    if marks and _has_bare_text(spans):
        parts.append((_SIG_BARE, "1"))
    if has_name:
        parts.append((_SIG_NAME, "1"))
    if _DASH_SPEECH.match(body):
        parts.append((_SIG_DASH, "sp" if re.match(r"^\s*[-—–]\s+", body) else "no"))
    if _QUOTED.search(body):
        parts.append((_SIG_QUOTE, "1"))
    return tuple(parts)


_SIG_WORDS = {
    _SIG_BARE: "голый текст рядом",
    _SIG_NAME: "имя в скобках",
    _SIG_QUOTE: "кавычки",
    _SIG_OOC: "OOC",
}


def signature_label(sig: tuple) -> str:
    """Сигнатура человеческими словами — для списка стилей и подписи мазка."""
    if not sig:
        return "пусто"
    words = []
    for key, value in sig:
        if key == _SIG_MARKS:
            words.append("без разметки" if value == "—" else value)
        elif key == _SIG_DASH:
            words.append("тире с пробелом" if value == "sp" else "тире вплотную")
        else:
            words.append(_SIG_WORDS.get(key, key))
    return ", ".join(words)


def signature_kinds(sig: tuple) -> list[str]:
    """Какие виды кусков встречаются в такой форме — что можно назначать."""
    if not sig or sig[0][0] == _SIG_OOC:
        return []
    marks = dict(sig).get(_SIG_MARKS, "—")
    kinds = [k for k in _MARKED_KINDS if marks != "—" and _KIND_MARKS[k] in marks.split("|")]
    if marks == "—" or dict(sig).get(_SIG_BARE):
        kinds.append("plain")
    return kinds


def snap_to_span(line: str, start: int, end: int) -> tuple[int, int, str]:
    """
    Кусок, на который легло выделение: его границы и вид.

    Мышью выделяют видимый текст, а в сообщении рядом с ним лежит обрамление.
    Поэтому границы подтягиваем: у размеченного куска — наружу, вместе со
    звёздочками (иначе они остались бы висеть отдельными огрызками), у голого
    текста — внутрь, без клея « - » на стыке.

    Вид пустой, а границы — исходные, если выделение не легло на кусок:
    обобщать не из чего, красим ровно то, что выделено.
    """
    text = line or ""
    offset = 0
    m = _BRACKET_NAME.match(text)
    if m:
        offset = m.end()
        text = text[offset:]

    pos = 0
    for span in _spans_of(text):
        base = pos + offset
        pos += len(span.raw)
        inner = _inner_range(span, base)
        outer = (base, base + len(span.raw))
        if _covers(start, end, *inner) or _covers(start, end, *outer):
            return (*(outer if span.kind != "plain" else inner), span.kind)
    return (start, end, "")


def trim_glue(text: str, *, head: bool = False, tail: bool = False) -> str:
    """
    Срезает клей « - », «—», «:» с краёв куска, оставшегося после разреза.

    Срезаем только ту сторону, что смотрит на разрез: с другой стороны тире
    может быть значимым — «-А за бутылку Бурбона?» это реплика, а не мусор.
    """
    out = text or ""
    if head:
        out = _SEP_HEAD.sub("", out)
    if tail:
        out = _SEP_TAIL.sub("", out)
    return out.strip()


def signature_of_span(line: str, start: int, end: int) -> tuple[tuple, str]:
    """
    Сигнатура строки и вид куска, попавшего в выделение [start, end).

    По ним строится правило «в такой форме этот вид означает такую роль». Вид
    пустой, если выделение не легло на границы куска.
    """
    return (signature(line), snap_to_span(line, start, end)[2])


def _inner_range(span: _Span, base: int) -> tuple[int, int]:
    """
    Границы значимого текста куска в исходной строке.

    Мышью выделяют слова, а не обрамление: у `**Ян закурил**` это «Ян закурил»,
    у голого « - Ну и денёк.» — «Ну и денёк.» без клея впереди.
    """
    raw = span.raw
    body = span.text if span.kind != "plain" else _SEP_TAIL.sub("", _SEP_HEAD.sub("", raw))
    body = body.strip()
    if not body:
        return (base, base + len(raw))
    at = raw.find(body)
    if at < 0:
        return (base, base + len(raw))
    return (base + at, base + at + len(body))


def _covers(start: int, end: int, low: int, high: int) -> bool:
    """Выделение легло на кусок, если совпало по краям с точностью до пробела."""
    return abs(start - low) <= 1 and abs(end - high) <= 1


# --- Хранение правил -------------------------------------------------------
# В prefs правило лежит как {"sig": [["marks","**"],["bare","1"]],
#                            "roles": {"strong": "action", "plain": "speech"}}.
# Сигнатура — список пар, а не словарь: порядок частей задаёт вид подписи, и
# JSON-объект его бы не сохранил.

def sig_to_json(sig: tuple) -> list[list[str]]:
    return [[k, v] for k, v in sig]


def sig_from_json(data) -> tuple:
    out = []
    for pair in data or []:
        if isinstance(pair, (list, tuple)) and len(pair) == 2:
            out.append((str(pair[0]), str(pair[1])))
    return tuple(out)


def load_style_rules(raw) -> dict[tuple, dict[str, str]]:
    """Список правил из prefs → карта «сигнатура → роли видов»."""
    rules: dict[tuple, dict[str, str]] = {}
    for item in raw or []:
        if not isinstance(item, dict):
            continue
        sig = sig_from_json(item.get("sig"))
        roles = {k: v for k, v in (item.get("roles") or {}).items()
                 if k in (*_MARKED_KINDS, "plain") and v in ROLES}
        if sig and roles:
            rules[sig] = {**rules.get(sig, {}), **roles}
    return rules


def dump_style_rules(rules: dict[tuple, dict[str, str]]) -> list[dict]:
    """Карта правил → список для prefs (стабильный порядок — по подписи)."""
    return [{"sig": sig_to_json(sig), "roles": roles}
            for sig, roles in sorted(rules.items(), key=lambda kv: signature_label(kv[0]))]


def invert_role(role: str) -> str:
    """Меняет речь и действие местами — когда конвенция угадана наоборот."""
    if role == ROLE_SPEECH:
        return ROLE_ACTION
    if role == ROLE_ACTION:
        return ROLE_SPEECH
    return role


def strip_action_marks(text: str) -> str:
    """Убирает обрамляющие звёздочки у действия («**встал**» → «встал»)."""
    m = _SPAN.fullmatch((text or "").strip())
    return m.group(2).strip() if m else (text or "").strip()


def split_at_selection(text: str, start: int, end: int) -> list[str]:
    """
    Режет текст выделением на «до / выделенное / после», сохраняя порядок.

    Пустые части выбрасываются, поэтому результат — от 1 до 3 фрагментов.
    Границы приводятся к диапазону строки; выделение схлопнутое (start == end)
    режет текст надвое по курсору.
    """
    text = text or ""
    start = max(0, min(int(start), len(text)))
    end = max(0, min(int(end), len(text)))
    if start > end:
        start, end = end, start
    parts = [text[:start], text[start:end], text[end:]]
    return [p.strip() for p in parts if p.strip()] or [text.strip()]


# ------------------------------ Чистка текста --------------------------------

CLEANUP_OPS = {
    "ooc": "убрать ((OOC)) в скобках",
    "mentions": "упоминания <@id> → ник Discord",
    "emoji": "убрать кастомные эмодзи <:name:id>",
    "markdown": "убрать markdown-разметку (* _ ~ ` ||)",
    "blank": "схлопнуть пустые строки",
    "spaces": "схлопнуть повторяющиеся пробелы",
    "dashes": "дефис в начале реплики → тире",
}


def resolve_mentions(text: str, names: dict[str, str] | None = None) -> str:
    """
    Подставляет вместо `<@id>` ник Discord из словаря; неизвестные убирает.

    Ник, а не имя персонажа: один игрок может вести несколько персонажей, и
    привязка id → персонаж была бы неверной в половине упоминаний.
    """
    names = names or {}
    text = text or ""

    def replace(m: re.Match) -> str:
        nick = (names.get(m.group(1)) or "").strip()
        if not nick:
            return ""
        tail = text[m.end():m.end() + 1]
        # «<@id>с осторожностью» — вернём съеденный пробел.
        space = " " if tail and (tail.isalnum() or tail in "«\"“") else ""
        return f"@{nick}{space}"

    out = _MENTION_BARE.sub("", _MENTION_ID.sub(replace, text))
    # После удаления нерасшифрованного упоминания остаётся висячий пробел.
    return re.sub(r"[ \t]+([,.!?;:…])", r"\1", out)


def cleanup_text(text: str, ops: list[str] | set[str], *,
                 mentions: dict[str, str] | None = None) -> str:
    """Применяет выбранные чистки к тексту. Неизвестные операции игнорируются."""
    out = text or ""
    ops = set(ops or ())
    if "ooc" in ops:
        out = _OOC_INLINE.sub("", out)
    if "mentions" in ops:
        out = resolve_mentions(out, mentions)
    if "emoji" in ops:
        out = _CUSTOM_EMOJI.sub("", out)
    if "markdown" in ops:
        out = _MD_CHARS.sub("", out)
    if "dashes" in ops:
        out = re.sub(r"^([ \t]*)-(?=[ \t]*\S)", r"\1— ", out, flags=re.MULTILINE)
    if "spaces" in ops:
        out = _MULTI_SPACE.sub(" ", out)
    if "blank" in ops:
        out = _MULTI_BLANK.sub("\n\n", out)
    return "\n".join(ln.rstrip() for ln in out.split("\n")).strip()


def found_mentions(text: str) -> set[str]:
    """Все id, упомянутые в тексте, — чтобы показать нерасшифрованные в UI."""
    return set(_MENTION_ID.findall(text or ""))


# --------------------------- Поиск и замена ----------------------------------

def apply_replace(text: str, find: str, repl: str, *, regex: bool = False,
                  case: bool = False) -> tuple[str, int]:
    """
    Замена в тексте. → (новый текст, число замен).

    regex=False — подстрока; case=False — регистр не учитывается.
    Некорректная регулярка поднимает re.error, вызывающий её ловит.
    """
    if not find:
        return (text, 0)
    flags = 0 if case else re.IGNORECASE
    pattern = find if regex else re.escape(find)
    new, n = re.subn(pattern, repl if regex else repl.replace("\\", "\\\\"),
                     text or "", flags=flags)
    return (new, n)
