"""私聊查看校园截止事项和个人提醒。"""

import logging
import sqlite3
from dataclasses import asdict, dataclass
from datetime import datetime, time, timedelta, timezone

from bot import events
from bot.router import Plugin

log = logging.getLogger("deadlines")
SHANGHAI = timezone(timedelta(hours=8))
SOURCES = {"canvas": "Canvas", "aihaoke": "知途好课", "academic": "第二课堂"}
PERIODS = ("今天", "明天", "本周", "未来7天")
PAGE_SIZE = 10
STALE_AFTER = timedelta(minutes=45)
USAGE = "用法：#截止 [今天｜明天｜本周｜未来7天] [页码]"


@dataclass(frozen=True)
class Deadline:
    due_at: float
    title: str
    context: str = ""
    url: str = ""


def save_snapshot(db, source: str, items: list[Deadline], *, partial: bool = False):
    """记录最近一次采集结果。存储失败时保留原有监控流程。"""
    try:
        db.save_deadline_snapshot(
            source, [asdict(item) for item in dict.fromkeys(items)], partial=partial
        )
    except sqlite3.Error:
        log.exception("保存截止清单失败: %s", source)


def _period_bounds(period: str, now: datetime) -> tuple[float, float]:
    midnight = datetime.combine(now.date(), time.min, tzinfo=SHANGHAI)
    tomorrow = midnight + timedelta(days=1)
    if period == "明天":
        return tomorrow.timestamp(), (tomorrow + timedelta(days=1)).timestamp()
    if period == "今天":
        end = tomorrow
    elif period == "本周":
        end = midnight + timedelta(days=7 - now.weekday())
    else:
        end = now + timedelta(days=7)
    return now.timestamp(), end.timestamp()


def _single_line(text, limit: int) -> str:
    return " ".join(str(text).split())[:limit]


def collect_deadline_entries(
    db, owner: str, lower: float, upper: float, now: datetime,
) -> tuple[list[tuple[float, str, str, str, str]], list[str]]:
    """汇总时间段内的校园截止事项和指定用户的个人提醒。"""
    entries = []
    statuses = []
    snapshots = db.deadline_snapshots()
    for source, label in SOURCES.items():
        snapshot = snapshots.get(source)
        if snapshot is None:
            statuses.append(f"{label}：暂无同步数据")
            continue
        stamp, partial, items = snapshot
        updated = datetime.fromtimestamp(stamp, SHANGHAI)
        flags = []
        if partial:
            flags.append("部分课程未同步")
        if now - updated >= STALE_AFTER:
            flags.append("可能过期")
        suffix = f"（{'、'.join(flags)}）" if flags else ""
        statuses.append(f"{label}：{updated:%m-%d %H:%M}{suffix}")
        entries.extend(
            (item["due_at"], label, item["title"], item["context"], item["url"])
            for item in items if lower <= item["due_at"] < upper
        )
    entries.extend(
        (r["fire_at"], "个人提醒", r["content"], f"#{r['id']}", "")
        for r in db.list_reminders(owner) if lower <= r["fire_at"] < upper
    )
    entries.sort()
    return entries, statuses


class DeadlinePlugin(Plugin):
    COMMANDS = (
        ("#截止", "[今天|明天|本周|未来7天] [页码]", True, "私聊查看统一截止清单"),
    )

    async def on_message(self, ev: events.MessageEvent) -> bool:
        parts = events.text_of(ev.segments).split()
        if not parts or parts[0] != "#截止":
            return False
        if not self.router.is_owner(ev.user_id):
            return True
        if ev.message_type != "private":
            await self.router.reply(ev, "请私聊发送 #截止，查看个人截止清单。")
            return True
        period = parts[1] if len(parts) > 1 else "未来7天"
        page_text = parts[2] if len(parts) == 3 else "1"
        if (len(parts) > 3 or period not in PERIODS or not page_text.isascii()
                or not page_text.isdecimal() or len(page_text) > 5 or int(page_text) < 1):
            await self.router.reply(ev, USAGE)
            return True
        now = datetime.now(SHANGHAI)
        message = self._render(str(ev.user_id), period, int(page_text), now)
        await self.router.reply(ev, self.router.build_message(message))
        return True

    def _render(self, owner: str, period: str, page: int, now: datetime) -> str:
        lower, upper = _period_bounds(period, now)
        entries, statuses = collect_deadline_entries(self.db, owner, lower, upper, now)
        pages = max(1, (len(entries) + PAGE_SIZE - 1) // PAGE_SIZE)
        if page > pages:
            return f"{period}的清单共 {pages} 页。{USAGE}"
        lines = [f"📅 {period} · {len(entries)} 项（北京时间）"]
        first = (page - 1) * PAGE_SIZE
        for stamp, source, title, context, url in entries[first:first + PAGE_SIZE]:
            due = datetime.fromtimestamp(stamp, SHANGHAI)
            label = f" [{_single_line(context, 45)}]" if context else ""
            lines.append(f"{due:%m-%d %H:%M} ｜ {source}{label} ｜ {_single_line(title, 75)}")
            if url:
                lines.append(_single_line(url, 160))
        if not entries:
            lines.append("当前数据中没有待办事项。")
        if pages > 1:
            lines.append(f"第 {page}/{pages} 页")
            if page < pages:
                lines.append(f"下一页：#截止 {period} {page + 1}")
        lines.extend(["", "校园数据更新时间", *statuses])
        return "\n".join(lines)
