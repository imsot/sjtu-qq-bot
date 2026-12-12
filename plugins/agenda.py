"""在 QQ 私聊中汇总今日课程、校园截止事项和个人待办。"""

import asyncio
import logging
import re
import sqlite3
from datetime import datetime, time, timedelta

import aiohttp

from bot import events
from bot.router import Plugin
from bot.sjtu_oauth import LessonsError
from plugins import sjtu_education
from plugins.deadlines import SHANGHAI, _period_bounds, _single_line, collect_deadline_entries

log = logging.getLogger("agenda")
BRIEFING_WINDOW = timedelta(hours=3)
DEFAULT_BRIEFING_TIME = "08:00"
CLOCK = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")
BRIEFING_USAGE = "发「#行程早报 开」开启、「#行程早报 08:30」开启并改时间，或「#行程早报 关」关闭。"
COURSE_LIMIT = 8
DEADLINE_LIMIT = 8
CHECKLIST_LIMIT = 4


def _briefing_setting(db, owner: int, default: str) -> tuple[bool, str]:
    stored = db.feature_value(f"agenda:{owner}", "briefing") or ""
    state, _, saved_time = stored.partition(" ")
    if state in ("on", "off") and CLOCK.fullmatch(saved_time):
        return state == "on", saved_time
    default = default.strip()
    return False, default if CLOCK.fullmatch(default) else DEFAULT_BRIEFING_TIME


def agenda_briefing_time(db, owner: int) -> str | None:
    """返回已启用的早报时间，供调度和每日问候共用。"""
    enabled, at = _briefing_setting(db, owner, DEFAULT_BRIEFING_TIME)
    return at if enabled else None


def _course_summary(start: datetime, finish: str, name: str, place: str) -> str:
    hours = start.strftime("%H:%M") + (f"–{finish}" if finish else "")
    return f"{hours} ｜ {_single_line(name, 54)} ｜ {_single_line(place, 44)}"


class AgendaPlugin(Plugin):
    COMMANDS = (
        ("#今日行程", "", True, "私聊汇总课程、校园截止事项、个人提醒和待办"),
        ("#行程早报", "[开|关|HH:MM]", True, "查看、开关或修改每日行程早报"),
    )

    def setup(self, router):
        super().setup(router)
        self._briefing_task = asyncio.create_task(self._briefing_loop())

    async def on_message(self, ev: events.MessageEvent) -> bool:
        parts = events.text_of(ev.segments).split()
        if not parts or parts[0] not in ("#今日行程", "#行程早报"):
            return False
        if not self.router.is_owner(ev.user_id):
            return True
        if ev.message_type != "private":
            await self.router.reply(ev, "请私聊机器人使用今日行程和行程早报。")
            return True

        try:
            if parts[0] == "#行程早报":
                reply = self._configure_briefing(ev.user_id, parts[1:])
            elif len(parts) == 1:
                reply = await self._render(ev.user_id, datetime.now(SHANGHAI))
            else:
                reply = "直接发送「#今日行程」即可。"
        except sqlite3.Error:
            log.exception("读取或保存行程失败")
            reply = "行程暂时无法读取或保存，请稍后重试。"
        await self.router.reply(ev, self.router.build_message(reply))
        return True

    def _configure_briefing(self, owner: int, args: list[str]) -> str:
        enabled, at = _briefing_setting(self.db, owner, self.cfg.MORNING_GREET_TIME)
        if not args:
            status = "已开启" if enabled else "已关闭"
            return f"行程早报{status}，设定时间为 {at}（北京时间）。\n{BRIEFING_USAGE}"
        if len(args) != 1:
            return BRIEFING_USAGE
        setting = args[0]
        if setting not in ("开", "关"):
            if not CLOCK.fullmatch(setting):
                return BRIEFING_USAGE
            at = setting
        enabled = setting != "关"
        self.db.set_feature_value(f"agenda:{owner}", "briefing", f"{'on' if enabled else 'off'} {at}")
        if enabled:
            return f"行程早报已开启，每天 {at}（北京时间）私聊发送。"
        return "行程早报已关闭。仍可发「#今日行程」查看。"

    async def _briefing_loop(self):
        while True:
            try:
                await self._send_briefing_if_due(datetime.now(SHANGHAI))
            except Exception:
                log.exception("行程早报检查失败")
            await asyncio.sleep(30)

    async def _send_briefing_if_due(self, now: datetime):
        owner = self.cfg.OWNER_QQ
        if not owner or self.client.ws is None or self.client.ws.closed:
            return
        at = agenda_briefing_time(self.db, owner)
        if at is None:
            return
        scheduled = datetime.combine(now.date(), time.fromisoformat(at), tzinfo=SHANGHAI)
        if not scheduled <= now < scheduled + BRIEFING_WINDOW:
            return
        scope = f"agenda:{owner}"
        today = now.date().isoformat()
        if self.db.feature_value(scope, "last_sent") == today:
            return
        message = await self._render(owner, now, title="行程早报")
        if agenda_briefing_time(self.db, owner) != at:
            return  # 查课表时主人可能关闭早报或更改时间。
        if await self.client.send_private_confirmed(owner, self.router.build_message(message)):
            self.db.set_feature_value(scope, "last_sent", today)

    async def _render(self, owner: int, now: datetime, *, title: str = "今日行程") -> str:
        lines = [f"📅 {title} · {now:%m-%d} 周{sjtu_education.DAYS[now.weekday()]}"]
        lines.extend(await self._course_lines(owner, now))

        lower, upper = _period_bounds("今天", now)
        entries, statuses = collect_deadline_entries(self.db, str(owner), lower, upper, now)
        lines.append(f"\n今日截止与提醒 · {len(entries)} 项")
        for stamp, source, item, context, _url in entries[:DEADLINE_LIMIT]:
            due = datetime.fromtimestamp(stamp, SHANGHAI)
            label = f" [{_single_line(context, 32)}]" if context else ""
            lines.append(f"{due:%H:%M} ｜ {source}{label} ｜ {_single_line(item, 60)}")
        if not entries:
            lines.append("现有数据中没有今日待截止事项或待发送提醒。")
        if len(entries) > DEADLINE_LIMIT:
            lines.append("发「#截止 今天」查看完整列表。")

        checklists = self.db.list_pending_checklists(owner, CHECKLIST_LIMIT)
        if checklists:
            lines.append("\n个人清单 · 待完成")
            for row in checklists:
                deadline = f" ｜ 截止 {_single_line(row['deadline'], 22)}" if row["deadline"] else ""
                title = _single_line(row["title"], 48)
                lines.append(f"#{row['id']} {title} ｜ {row['completed']}/{row['total']} 已完成{deadline}")
            lines.append("发「#清单」查看详情。")

        lines.extend(("\n校园数据更新时间", *statuses))
        return "\n".join(lines)

    async def _course_lines(self, owner: int, now: datetime) -> list[str]:
        try:
            lessons, _using_local = await asyncio.wait_for(sjtu_education.load_effective_lessons(owner), timeout=22)
            if _using_local and not lessons:
                return ["本地课表为空，请重新同步。"]
            scheduled, missing_dates = sjtu_education._dated_classes(lessons)
        except (LessonsError, aiohttp.ClientError, OSError, TimeoutError, ValueError, KeyError, TypeError):
            return ["\n课表暂时不可用，可以发「#今日课表」核对。"]

        by_start = sorted(scheduled)
        today = [course for course in by_start if course[0].date() == now.date()]
        upcoming = next((course for course in by_start if course[0] >= now), None)
        lines = [f"\n今日课程 · {len(today)} 节"]
        if upcoming is not None:
            date = f"{upcoming[0]:%m-%d} " if upcoming[0].date() != now.date() else ""
            lines.append(f"下一节 ｜ {date}{_course_summary(*upcoming)}")
        lines.extend(_course_summary(*course) for course in today[:COURSE_LIMIT])
        if not today:
            lines.append("没有查到今天的排课。")
        if len(today) > COURSE_LIMIT or missing_dates:
            lines.append("发「#课表」核对其余排课。")
        return lines
