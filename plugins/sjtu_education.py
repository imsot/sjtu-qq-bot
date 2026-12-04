"""交大公开培养计划与经本人授权的只读课表。"""

import asyncio
import re
from datetime import datetime
from urllib.parse import urlencode

import aiohttp

from bot import events
from bot.router import Plugin
from bot.sjtu_oauth import LessonsError, access_token
from plugins.deadlines import SHANGHAI
from plugins.notice_guidance import message_groups

PLAN_BASE = "https://i.sjtu.edu.cn/jxzxjhgl/"
PLAN_INDEX = PLAN_BASE + "pyjhxxcx_cxPyjhxxIndex.html"
LESSONS_URL = "https://api.sjtu.edu.cn/v1/me/lessons"
DAYS = "一二三四五六日"


async def fetch_plans(session, grade: str) -> list[dict]:
    # 使用普通匿名会话初始化学校页面，不需要 jAccount 凭证。
    async with session.get(PLAN_INDEX, allow_redirects=False) as response:
        if response.status != 200:
            raise LessonsError("培养计划查询页暂时不可用。")
        await response.read()
    rows = []
    for page in range(1, 26):
        form = {"njdm_id": grade, "queryModel.currentPage": str(page), "queryModel.showCount": "100"}
        async with session.post(PLAN_INDEX, params={"doType": "query"}, data=form,
                                allow_redirects=False) as response:
            if response.status != 200:
                raise LessonsError("培养计划查询暂时不可用。")
            data = await response.json(content_type=None)
        items = data["items"]
        if not isinstance(items, list):
            raise ValueError("invalid items")
        rows.extend(items)
        if not items or len(rows) >= int(data["totalResult"]):
            return rows
    raise LessonsError("培养计划查询超过分页上限，请使用官网查询。")


def plan_lines(rows: list[dict], grade: str, keyword: str) -> list[str]:
    found = {}
    for row in rows:
        name = row.get("ejzymc") or row.get("yjzymc") or row.get("dlmc") or "未命名方案"
        college = row.get("jgmc") or ""
        plan_id = row.get("ejzydm") or row.get("yjzydm") or row.get("dldm")
        if keyword.casefold() not in f"{college} {name}".casefold():
            continue
        found[(college, name, plan_id)] = None
    if not found:
        return [f"{grade} 级没有匹配的培养计划。", PLAN_INDEX]
    lines = [f"🎓 {grade} 级培养计划 · 匹配 {len(found)} 条"]
    for college, name, plan_id in list(found)[:8]:
        lines.append(" · ".join(part for part in (college, name) if part))
        if plan_id:
            query = urlencode({"jxzxjhxx_id": plan_id})
            lines.append(f"{PLAN_BASE}pyjhxxcx_cxPyjhylIndex.html?{query}")
    if len(found) > 8:
        lines.append("以上显示前 8 条，加上专业或学院关键词可缩小范围。")
    lines.append(f"官网查询入口\n{PLAN_INDEX}")
    return lines


async def fetch_lessons(session, owner: int, term: str = "") -> list[dict]:
    url = f"{LESSONS_URL}/{term}" if term else LESSONS_URL
    token = await access_token(session, owner)
    for attempt in range(2):
        async with session.get(url, headers={"Authorization": f"Bearer {token}"},
                               allow_redirects=False) as response:
            if response.status == 200:
                data = await response.json(content_type=None)
                if str(data.get("errno", 0)) == "0" and isinstance(data.get("entities"), list):
                    return data["entities"]
                raise LessonsError("交大课表接口返回异常，请检查 lessons 授权。")
            status = response.status
        if status not in (401, 403):
            raise LessonsError(f"交大课表接口暂时不可用（HTTP {status}）。")
        if not attempt:
            token = await access_token(session, owner, refresh=True)
    raise LessonsError("交大课表接口拒绝访问，请确认账号已授权 lessons 权限。")


def _as_datetime(value) -> datetime | None:
    try:
        stamp = int(value)
        return datetime.fromtimestamp(stamp, SHANGHAI) if stamp > 0 else None
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _name(lesson: dict) -> str:
    return (lesson.get("course") or {}).get("name") or lesson.get("name") or "未命名课程"


def schedule_lines(lessons: list[dict], *, today=None) -> list[str]:
    if today is not None:
        scheduled = set()
        missing_dates = 0
        for lesson in lessons:
            for meeting in lesson.get("classes") or []:
                schedule = meeting.get("schedule") or {}
                start = _as_datetime(schedule.get("start"))
                if start is None:
                    missing_dates += 1
                elif start.date() == today:
                    finish = _as_datetime(schedule.get("finish"))
                    place = (meeting.get("classroom") or {}).get("name") or "地点暂缺"
                    scheduled.add((start, finish.strftime("%H:%M") if finish else "", _name(lesson), place))
        lines = [f"📅 今日课表 · {today:%m-%d}"]
        for start, end, name, place in sorted(scheduled):
            hours = start.strftime("%H:%M") + (f"–{end}" if end else "")
            lines.append(f"{hours}　{name}　{place}")
        if not scheduled:
            lines.append("没有查到带今日日期的排课。")
        if missing_dates:
            lines.append("部分排课缺少具体日期，可发「#课表」按星期和节次核对。")
        return lines

    lines = [f"📅 学期课表 · {len(lessons)} 门课"]
    for lesson in lessons:
        lines.append(_name(lesson))
        slots = set()
        for meeting in lesson.get("classes") or []:
            schedule = meeting.get("schedule") or {}
            day = str(schedule.get("day"))
            period = str(schedule.get("period"))
            weekday = f"周{DAYS[int(day)]}" if len(day) == 1 and day in "0123456" else "星期暂缺"
            section = f"第 {int(period) + 1} 节起" if period.isascii() and period.isdecimal() else "节次暂缺"
            place = (meeting.get("classroom") or {}).get("name") or "地点暂缺"
            slots.add(f"{weekday} {section} · {place}")
        lines.extend(f"  {slot}" for slot in sorted(slots))
        if not slots:
            lines.append("  暂无排课")
    return lines


class SjtuEducationPlugin(Plugin):
    COMMANDS = (
        ("#培养计划", "<年级> [学院或专业]", False, "查询交大公开培养计划"),
        ("#课表", "[学期]", True, "私聊读取已授权账号的学期课表"),
        ("#今日课表", "", True, "私聊查看今天的课表"),
    )

    async def on_message(self, ev: events.MessageEvent) -> bool:
        text = events.text_of(ev.segments).strip()
        command, *args = text.split(maxsplit=2) or [""]
        natural = re.fullmatch(r"(?:帮我|请)?(?:查一下|查询|查)\s*(20\d{2})\s*级\s*(.*?)\s*(?:的)?培养计划[。？?]?", text)
        if natural:
            command, args = "#培养计划", list(natural.groups())
        if command not in ("#培养计划", "#课表", "#今日课表"):
            return False
        if command != "#培养计划":
            if not self.router.is_owner(ev.user_id):
                return True
            if ev.message_type != "private":
                await self.router.reply(ev, "请私聊机器人查看个人课表。")
                return True
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8)) as session:
                if command == "#培养计划":
                    grade = args[0].removesuffix("级") if args else ""
                    if not re.fullmatch(r"20[0-9]{2}", grade):
                        raise LessonsError("用法：#培养计划 2025 计算机")
                    if self.router.in_cooldown(("sjtu_plans", ev.user_id), 3):
                        raise LessonsError("请稍等几秒再查询。")
                    plans = await asyncio.wait_for(fetch_plans(session, grade), timeout=22)
                    lines = plan_lines(plans, grade, args[1] if len(args) == 2 else "")
                else:
                    if args and (len(args) != 1 or command == "#今日课表"
                                 or not re.fullmatch(r"20[0-9]{2}-20[0-9]{2}-[1-3]", args[0])):
                        raise LessonsError("用法：#课表 或 #课表 2026-2027-1")
                    lessons = await fetch_lessons(session, ev.user_id, args[0] if args else "")
                    today = datetime.now(SHANGHAI).date() if command == "#今日课表" else None
                    lines = schedule_lines(lessons, today=today)
        except LessonsError as exc:
            lines = [str(exc)]
        except (aiohttp.ClientError, OSError, TimeoutError, ValueError, KeyError, TypeError):
            lines = ["查询暂时失败，请稍后再试。"]
        for group in message_groups(lines):
            await self.router.reply(ev, self.router.build_message("\n".join(group)))
        return True
