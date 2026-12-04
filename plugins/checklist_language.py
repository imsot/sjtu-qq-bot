"""识别私聊中的清单创建请求，并解析北京时间的截止日期。"""

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta

_CREATE = re.compile(
    r"^(?:(?:请你|请|麻烦你|麻烦|可以|能不能|能否|你能|你可以|我想要|我想|想|帮我|给我|替我)\s*)*"
    r"(?:新建|创建|建立|建|做|列(?!一下|一遍|出)|记|生成|整理(?=\s*(?:一个|个|一份|份|一张|张)))\s*"
    r"(?:一个|个|一份|份|一张|张)?\s*(?!(?:我的|这个|这份|上次|已有|刚才|现有|之前的))"
    r"(?P<title>[^，,。！？?!：:；;\n]{0,32}?)\s*(?:待办清单|检查清单|清单|待办列表|checklist)",
    re.IGNORECASE,
)
_TURN_INTO = re.compile(
    r"^(?:请|帮我|请帮我)?把(?P<items>[^，,。！？?!：:；;\n]{1,140}?)"
    r"(?:列成|做成|整理成|写成)(?:一个|一份|个)?(?:待办清单|清单|checklist)",
    re.IGNORECASE,
)
_NOT_A_REQUEST = re.compile(r"^(?:是什么|有什么|怎么|如何|是什么意思|的(?:功能|命令|方法)|[？?])")
_CLAUSES = re.compile(r"[，,。；;\r\n]+")
_TITLE = re.compile(r"^(?:名字|名称|标题)(?:是|为|叫)?\s*[:：]?\s*|^(?:取名为?|名为|叫作|叫)\s*")
_NOTE = re.compile(r"^(?:并|再|顺便|还有)?(?:备注|附注)(?:是|为|写成)?\s*[:：]?\s*")
_ITEMS = re.compile(
    r"^(?:事项|条目|任务|要做的)(?:包括|有|是|为)?\s*[:：]?\s*"
    r"|^(?:包含|包括|列上)\s*[:：]?\s*"
    r"|^内容(?:是|为|[:：])\s*"
)
_ITEM_INTRO = re.compile(r"^(?:我?要|需要|记得)\s*(?=看|做|完成|检查|买|带|提交|联系|整理|准备|确认)")
_ITEM_BREAK = re.compile(
    r"[、|｜]+|然后|以及|和(?=买|做|看|带|倒|订|收拾|复习|检查|打印|联系|整理|准备|确认|提交)"
    r"|再(?!次)(?=.{2,})"
)
_DEADLINE = re.compile(
    r"^(?:截止(?:时间|日期)?|完成时间|到期(?:时间|日期)?|最晚|最迟)\s*(?:设为|是|为|在|到)?\s*[:：]?\s*"
)
_BEFORE = re.compile(r"^\s*(?:之前|以前|前)(?:必须|务必|要)?(?:做完|完成|搞定|弄完|办完)?")
_AFTER_DATE = re.compile(r"^\s*(?:截止|到期|交付)(?:[为是])?")
_DAY = re.compile(r"^(今天|明天|后天|今晚上|明晚上|今晚|明晚|后晚|今早|明早)")
_WEEK = re.compile(r"^(本|这|下)?(?:周|星期)\s*([一二三四五六日天1-7])")
_CALENDAR = re.compile(
    r"^(?:(?P<year>\d{4})[年./-])?(?P<month>\d{1,2})[月./-](?P<day>\d{1,2})(?:日|号)?"
    r"(?!\d)"
)
_NUM = r"[0-9零〇一二两三四五六七八九十]+"
_RELATIVE = re.compile(rf"^(?P<count>{_NUM})\s*(?P<unit>分钟?|小时|天)\s*(?:之)?(?:后|内)")
_PART = re.compile(r"^(凌晨|早上|上午|中午|下午|傍晚|晚上|夜里|晚|早)")
_CLOCK = re.compile(
    rf"^(?P<hour>{_NUM})\s*(?:[:](?P<colon>\d{{2}})(?!\d)|[点时]\s*"
    rf"(?P<zh>半|一刻|三刻|{_NUM}分?)?)"
)
_DIGITS = {char: digit for char, digit in zip("零一二三四五六七八九", range(10))}
_DIGITS.update({"〇": 0, "两": 2})
_WEEKDAYS = dict(zip("一二三四五六日", range(7))) | {"天": 6}
_DUE_HINT = "请把截止时间说具体一些，比如「明晚8点」「下周三18:30」或「12月10日」。"


@dataclass
class NaturalChecklist:
    title: str = ""
    items: list[str] = field(default_factory=list)
    deadline: str | None = None
    note: str = ""


def creation_intent(text: str) -> bool:
    return _intent_match(text) is not None


def _intent_match(text: str) -> re.Match | None:
    match = _CREATE.match(text) or _TURN_INTO.match(text)
    if not match or _NOT_A_REQUEST.match(text[match.end():].lstrip(" \t,，:：")):
        return None
    return match


def _number(raw: str) -> int:
    if raw.isascii() and raw.isdecimal():
        if len(raw) > 4:
            raise ValueError(_DUE_HINT)
        return int(raw)
    if raw in _DIGITS:
        return _DIGITS[raw]
    if re.fullmatch(r"[一二两三四五六七八九]?十[一二三四五六七八九]?", raw):
        tens, ones = raw.split("十")
        return 10 * (_DIGITS[tens] if tens else 1) + _DIGITS.get(ones, 0)
    raise ValueError(_DUE_HINT)


def _calendar_day(text: str, now: datetime) -> tuple[date, str, str] | None:
    if match := _DAY.match(text):
        day = match[0]
        delta = 0 if day.startswith("今") else 1 if day.startswith("明") else 2
        part = "晚上" if "晚" in day else "早上" if day.endswith("早") else ""
        return now.date() + timedelta(days=delta), text[match.end():], part
    if match := _WEEK.match(text):
        weekday = int(match[2]) - 1 if match[2].isascii() else _WEEKDAYS[match[2]]
        if match[1]:
            delta = weekday - now.weekday() + (7 if match[1] == "下" else 0)
        else:
            delta = (weekday - now.weekday()) % 7
        return now.date() + timedelta(days=delta), text[match.end():], ""
    if match := _CALENDAR.match(text):
        try:
            parsed = date(int(match["year"] or now.year), int(match["month"]), int(match["day"]))
        except ValueError as exc:
            raise ValueError(_DUE_HINT) from exc
        return parsed, text[match.end():], ""
    return None


def _clock_time(text: str, implied_part: str) -> tuple[time | None, str, int]:
    part_match = _PART.match(text)
    part = part_match[0] if part_match else implied_part
    clock_text = text[part_match.end():].lstrip() if part_match else text
    match = _CLOCK.match(clock_text)
    if not match:
        if part:
            raise ValueError(_DUE_HINT)
        return None, text, 0
    hour = _number(match["hour"])
    minute_text = (match["colon"] or match["zh"] or "0").removesuffix("分")
    special = {"半": 30, "一刻": 15, "三刻": 45}
    minute = special[minute_text] if minute_text in special else _number(minute_text)
    day_shift = 0
    if (part in ("晚上", "夜里", "晚") and hour in (0, 12)) or (not part and hour == 24 and minute == 0):
        hour, day_shift = 0, 1
    elif part in ("中午", "下午", "傍晚", "晚上", "夜里", "晚") and 1 <= hour <= 11:
        hour += 12
    if part == "凌晨" and hour == 12:
        hour = 0
    try:
        parsed = time(hour, minute)
    except ValueError as exc:
        raise ValueError(_DUE_HINT) from exc
    return parsed, clock_text[match.end():], day_shift


def _extract_deadline(clause: str, now: datetime) -> tuple[str, str] | None:
    text = unicodedata.normalize("NFKC", clause)
    start = _DEADLINE.match(text)
    if start:
        text = text[start.end():]
    else:
        text = re.sub(r"^(?:我?要在|请在|需要在|希望在|在)\s*", "", text, count=1)

    relative = _RELATIVE.match(text)
    if relative:
        amount = _number(relative["count"])
        unit = relative["unit"]
        minutes_per_unit = {"小时": 60, "天": 1440}
        due = now + timedelta(minutes=amount * minutes_per_unit.get(unit, 1))
        value = due.strftime("%Y-%m-%d %H:%M")
        rest = text[relative.end():].strip()
        return value, re.sub(r"^(?:完成|做完|搞定)\s*", "", rest, count=1)

    parsed = _calendar_day(text, now)
    if not parsed:
        if start or text.endswith(("截止", "到期", "前完成")):
            raise ValueError(_DUE_HINT)
        return None
    day, tail, part = parsed
    tail = tail.lstrip()
    if part and tail and not _CLOCK.match(tail) and not _PART.match(tail):
        if start or _BEFORE.match(tail) or _AFTER_DATE.match(tail):
            raise ValueError(_DUE_HINT)
        return None
    clock, rest, day_shift = _clock_time(tail, part)
    rest = rest.strip()
    suffix = _BEFORE.match(rest) or _AFTER_DATE.match(rest)
    if not start and rest and not suffix:
        if text.endswith(("截止", "到期", "前完成")):
            raise ValueError(_DUE_HINT)
        return None
    if suffix:
        rest = rest[suffix.end():].strip(" :：")
        if rest in ("提交", "交上去"):
            rest = ""
    if start and rest and not _ITEMS.match(rest):
        raise ValueError(_DUE_HINT)
    try:
        day += timedelta(days=day_shift)
    except OverflowError as exc:
        raise ValueError(_DUE_HINT) from exc
    value = f"{day:%Y-%m-%d} {clock:%H:%M}" if clock is not None else day.isoformat()
    return value, rest


def _split_items(text: str) -> list[str]:
    text = _ITEMS.sub("", text, count=1).strip(" :：")
    text = _ITEM_INTRO.sub("", text, count=1)
    if text.startswith("先") and "再" in text:
        text = text[1:]
    return [part.strip(" 。！？!?、") for part in _ITEM_BREAK.split(text) if part.strip(" 。！？!?、")]


def parse_checklist(text: str, now: datetime) -> NaturalChecklist | None:
    match = _intent_match(text)
    if match is None:
        return None
    fields = match.groupdict()
    draft = NaturalChecklist(title=(fields.get("title") or "").strip().removesuffix("的").strip())
    if fields.get("items"):
        draft.items.extend(_split_items(fields["items"]))
    remainder = text[match.end():].strip(" ,，：:。！!；;\n")
    notes = []
    inside_note = False
    for raw in _CLAUSES.split(remainder):
        clause = raw.strip()
        if not clause:
            continue
        if note := _NOTE.match(clause):
            inside_note = True
            notes.append(clause[note.end():].strip())
            continue
        if inside_note and not (_TITLE.match(clause) or _ITEMS.match(clause) or _DEADLINE.match(clause)):
            notes.append(clause)
            continue
        inside_note = False
        if title := _TITLE.match(clause):
            draft.title = clause[title.end():].strip(" “”…「」《》\"")
            continue
        if not _ITEMS.match(clause) and (deadline := _extract_deadline(clause, now)):
            value, clause = deadline
            if draft.deadline and draft.deadline != value:
                raise ValueError("我识别到了两个不同的截止时间。请再发一遍，并明确选一个。")
            draft.deadline = value
        draft.items.extend(_split_items(clause))
    draft.note = "，".join(note for note in notes if note)
    return draft
