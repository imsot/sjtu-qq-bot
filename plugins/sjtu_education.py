"""交大公开培养计划和个人课表查询。"""

import asyncio
import hashlib
import json
import logging
import re
import tempfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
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
LOCAL_TIMETABLE_PATH = Path(__file__).resolve().parent.parent / "data" / "sjtu_timetable.txt"
DAYS = "一二三四五六日"
CLASS_REMINDER_LEAD = timedelta(minutes=15)
REMOTE_CACHE_SECONDS = 5 * 60
_LESSONS_FETCH_LOCK = asyncio.Lock()
log = logging.getLogger("sjtu_education")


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


async def _fetch_online_lessons(owner: int, term: str = "") -> list[dict]:
    # 查询过程中可能续期。串行执行，避免两个请求同时用掉同一个刷新令牌。
    async with _LESSONS_FETCH_LOCK:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8)) as session:
            return await fetch_lessons(session, owner, term)


async def load_effective_lessons(owner: int) -> tuple[list[dict], bool]:
    """优先使用本地逐日课表（含导出时应用的调休），缺失时查询已授权课表。"""
    local = read_local_lessons(LOCAL_TIMETABLE_PATH)
    if local is not None:
        return local, True
    return await _fetch_online_lessons(owner), False


def read_local_lessons(path: Path) -> list[dict] | None:
    try:
        rows = path.read_text(encoding="utf-8-sig").splitlines()
    except FileNotFoundError:
        return None
    except UnicodeDecodeError as exc:
        raise LessonsError(f"请将本地课表 {path.name} 保存为 UTF-8 编码。") from exc

    lessons = []
    for number, row in enumerate(rows, start=1):
        if not row.strip():
            continue
        fields = [field.strip() for field in row.split("|", 4)]
        try:
            date, first, last, course, room = fields
            start = datetime.strptime(f"{date} {first}", "%Y-%m-%d %H:%M").replace(tzinfo=SHANGHAI)
            schedule = {"start": int(start.timestamp())}
            if last:
                finish = datetime.strptime(f"{date} {last}", "%Y-%m-%d %H:%M").replace(tzinfo=SHANGHAI)
                if finish <= start:
                    raise ValueError("class ends before it starts")
                schedule["finish"] = int(finish.timestamp())
            if not course:
                raise ValueError("missing course title")
        except ValueError as exc:
            raise LessonsError(
                f"本地课表 {path.name} 第 {number} 行格式有误。请填写 YYYY-MM-DD | 开始时间 | "
                "结束时间 | 课程 | 教室。时间使用 HH:MM，结束时间可留空。"
            ) from exc
        lessons.append({"name": course, "classes": [{"schedule": schedule, "classroom": {"name": room}}]})
    return lessons


def _as_datetime(value) -> datetime | None:
    try:
        stamp = int(value)
        return datetime.fromtimestamp(stamp, SHANGHAI) if stamp > 0 else None
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _name(lesson: dict) -> str:
    return (lesson.get("course") or {}).get("name") or lesson.get("name") or "未命名课程"


@dataclass(frozen=True)
class ClassMeeting:
    start: datetime
    finish: datetime | None
    name: str
    place: str

    def sort_key(self) -> tuple[datetime, datetime, str, str]:
        return self.start, self.finish or self.start, self.name, self.place

    def display_row(self) -> tuple[datetime, str, str, str]:
        end = self.finish.strftime("%H:%M") if self.finish else ""
        return self.start, end, self.name, self.place

    def uid(self) -> str:
        identity = json.dumps((self.start.isoformat(), self.finish.isoformat() if self.finish else "",
                               self.name, self.place), ensure_ascii=False)
        return hashlib.sha256(identity.encode("utf-8")).hexdigest() + "@sjtu-qqbot.local"


def _dated_meetings(lessons: list[dict]) -> tuple[set[ClassMeeting], int]:
    scheduled = set()
    missing_dates = 0
    for lesson in lessons:
        for meeting in lesson.get("classes") or []:
            schedule = meeting.get("schedule") or {}
            start = _as_datetime(schedule.get("start"))
            if start is None:
                missing_dates += 1
                continue
            finish = _as_datetime(schedule.get("finish"))
            if finish is not None and finish <= start:
                finish = None
            place = (meeting.get("classroom") or {}).get("name") or "地点暂缺"
            scheduled.add(ClassMeeting(start, finish, str(_name(lesson)), str(place)))
    return scheduled, missing_dates


def _dated_classes(lessons: list[dict]) -> tuple[set[tuple[datetime, str, str, str]], int]:
    meetings, missing_dates = _dated_meetings(lessons)
    return {meeting.display_row() for meeting in meetings}, missing_dates


def _ics_escape(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return text.replace("\\", "\\\\").replace("\n", "\\n").replace(",", "\\,").replace(";", "\\;")


def _ics_fold(line: str) -> str:
    fragments = []
    fragment = ""
    size = 0
    for char in line:
        width = len(char.encode("utf-8"))
        if size + width > 75:
            fragments.append(fragment)
            fragment, size = " ", 1
        fragment += char
        size += width
    fragments.append(fragment)
    return "\r\n".join(fragments)


def _ics_datetime(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def timetable_ics(meetings: set[ClassMeeting], *, now: datetime) -> bytes:
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//SJTU QQ Bot//Timetable//ZH",
             "CALSCALE:GREGORIAN", "X-WR-CALNAME:交大课表"]
    stamp = _ics_datetime(now)
    for meeting in sorted(meetings, key=ClassMeeting.sort_key):
        lines.extend(("BEGIN:VEVENT", f"UID:{meeting.uid()}", f"DTSTAMP:{stamp}",
                      f"DTSTART:{_ics_datetime(meeting.start)}"))
        if meeting.finish:
            lines.append(f"DTEND:{_ics_datetime(meeting.finish)}")
        lines.extend((f"SUMMARY:{_ics_escape(meeting.name)}", f"LOCATION:{_ics_escape(meeting.place)}",
                      "END:VEVENT"))
    lines.append("END:VCALENDAR")
    return ("\r\n".join(_ics_fold(line) for line in lines) + "\r\n").encode("utf-8")


def _class_line(start: datetime, end: str, name: str, place: str) -> str:
    hours = start.strftime("%H:%M") + (f"–{end}" if end else "")
    return f"{hours}　{name}　{place}"


def schedule_lines(lessons: list[dict], *, today=None) -> list[str]:
    if today is not None:
        scheduled, missing_dates = _dated_classes(lessons)
        matches = sorted(row for row in scheduled if row[0].date() == today)
        lines = [f"📅 今日课表 · {today:%m-%d}"]
        lines.extend(_class_line(*row) for row in matches)
        if not matches:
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


def next_class_lines(lessons: list[dict], *, now: datetime) -> list[str]:
    scheduled, missing_dates = _dated_classes(lessons)
    upcoming = sorted(row for row in scheduled if row[0] >= now)
    if not upcoming:
        lines = ["没有查到待上的课。"]
        if missing_dates:
            lines = ["没查到本学期还有带具体开课时间的课程。"]
    else:
        start = upcoming[0][0]
        day = "今天" if start.date() == now.date() else f"周{DAYS[start.weekday()]}"
        title = "下一节课（已知时间）" if missing_dates else "下一节课"
        lines = [f"📅 {title} · {start:%m-%d} {day}"]
        lines.extend(_class_line(*row) for row in upcoming if row[0] == start)
        minutes = int((start - now).total_seconds() // 60)
        days, minutes = divmod(minutes, 24 * 60)
        hours, minutes = divmod(minutes, 60)
        duration = " ".join(
            f"{value} {unit}"
            for value, unit in ((days, "天"), (hours, "小时"), (minutes, "分钟"))
            if value
        )
        lines.append("现在开始" if start == now else f"距上课还有 {duration or '不到 1 分钟'}")
    if missing_dates:
        lines.append("部分排课缺少具体日期，可发「#课表」按星期和节次核对。")
    return lines


def timetable_status():
    from bot.sjtu_oauth import TOKEN_PATH
    import os
    local = read_local_lessons(LOCAL_TIMETABLE_PATH)
    if local is None:
        known = TOKEN_PATH.exists() or os.getenv("SJTU_LESSONS_ACCESS_TOKEN")
        return ["未同步本地课表", "在线授权待验证" if known else "请同步课表或完成在线授权。"]
    stamp = datetime.fromtimestamp(LOCAL_TIMETABLE_PATH.stat().st_mtime, SHANGHAI)
    rows, _ = _dated_classes(local)
    lines = ["来自本地课表", f"更新于 {stamp:%Y-%m-%d %H:%M}"]
    if not rows:
        return lines + ["课表文件为空，请重新同步。"]
    start, end = min(rows)[0], max(rows)[0]
    lines.append(f"{start:%Y-%m-%d} 至 {end:%Y-%m-%d}，共 {len(rows)} 次课")
    now = datetime.now(SHANGHAI)
    if now.date() > end.date() or now - stamp > timedelta(days=30):
        lines.append("课表可能已过期，请核对学期并重新同步。")
    return lines


class SjtuEducationPlugin(Plugin):
    COMMANDS = (
        ("#培养计划", "<年级> [学院或专业]", False, "查询交大公开培养计划"),
        ("#课表状态", "", True, "查看来源、更新时间与有效日期"),
        ("#课表", "[学期]", True, "优先显示本地课表，指定学期查询在线课表"),
        ("#今日课表", "", True, "私聊查看今天的课表"),
        ("#下一节课", "", True, "私聊查看下一节课的时间和教室"),
        ("#课前提醒", "[开启|关闭|状态]", True, "私聊设置提前 15 分钟的上课提醒"),
        ("#导出课表", "", True, "将带日期的课表导出为可导入日历的 .ics 文件"),
    )

    def setup(self, router):
        super().setup(router)
        self._remote_lessons = None
        self._next_remote_check = 0.0
        if self.cfg.OWNER_QQ and self.db is not None:
            self._reminder_task = asyncio.create_task(self._class_reminder_loop(self.cfg.OWNER_QQ))

    @staticmethod
    def _reminder_scope(owner: int) -> str:
        return f"course_reminders:{owner}"

    def _reminders_enabled(self, owner: int) -> bool:
        return self.db.feature_value(self._reminder_scope(owner), "enabled") == "1"

    def _reminder_command(self, owner: int, args: list[str]) -> str:
        mode = args[0] if len(args) == 1 else "状态" if not args else ""
        mode = {"开": "开启", "关": "关闭"}.get(mode, mode)
        if mode not in ("开启", "关闭", "状态"):
            raise LessonsError("用法：#课前提醒 [开启|关闭|状态]")
        if mode != "状态":
            self.db.set_feature_value(self._reminder_scope(owner), "enabled", "1" if mode == "开启" else "0")
        if self._reminders_enabled(owner):
            return "课前提醒已开启。每节课开始前 15 分钟，私聊发送时间和教室。"
        return "课前提醒已关闭。发送「#课前提醒 开启」即可启用。"

    async def _reminder_lessons(self, owner: int) -> list[dict] | None:
        local = read_local_lessons(LOCAL_TIMETABLE_PATH)
        if local is not None:
            return local
        now = asyncio.get_running_loop().time()
        if now >= self._next_remote_check:
            self._next_remote_check = now + REMOTE_CACHE_SECONDS
            self._remote_lessons = None
            self._remote_lessons = await _fetch_online_lessons(owner)
        return self._remote_lessons

    async def _class_reminder_loop(self, owner: int):
        while True:
            try:
                ws = self.client.ws
                if ws is not None and not ws.closed and self._reminders_enabled(owner):
                    lessons = await self._reminder_lessons(owner)
                    if lessons is not None:
                        await self._send_class_reminders(owner, lessons, now=datetime.now(SHANGHAI))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("课前提醒本轮检查失败（%s）", type(exc).__name__)
            await asyncio.sleep(30)

    async def _send_class_reminders(self, owner: int, lessons: list[dict], *, now: datetime):
        meetings, _ = _dated_meetings(lessons)
        scope = self._reminder_scope(owner)
        stored = json.loads(self.db.feature_value(scope, "sent") or "{}")
        timestamp = now.timestamp()
        sent = {uid: start for uid, start in stored.items() if start > timestamp}
        if sent != stored:
            self.db.set_feature_value(scope, "sent", json.dumps(sent))
        for meeting in sorted(meetings, key=ClassMeeting.sort_key):
            if not now < meeting.start <= now + CLASS_REMINDER_LEAD:
                continue
            uid = meeting.uid()
            if uid in sent:
                continue
            if not self._reminders_enabled(owner):
                break
            line = _class_line(*meeting.display_row())
            message = self.router.build_message(f"⏰ 课前提醒 · {meeting.start:%m-%d}\n{line}")
            if await self.client.send_private_confirmed(owner, message):
                sent[uid] = meeting.start.timestamp()
                self.db.set_feature_value(scope, "sent", json.dumps(sent))

    async def _export_timetable(self, owner: int) -> str:
        lessons, _ = await load_effective_lessons(owner)
        meetings, missing_dates = _dated_meetings(lessons)
        if not meetings:
            raise LessonsError("没有带具体日期的课程可导出。请先同步本地课表，再试一次。")
        path = LOCAL_TIMETABLE_PATH.with_suffix(".ics")
        path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = None
        try:
            with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as file:
                temp_path = Path(file.name)
                file.write(timetable_ics(meetings, now=datetime.now(SHANGHAI)))
            temp_path.replace(path)
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)

        response = await self.client.call_action("upload_private_file", {
            "user_id": str(owner), "file": path.resolve().as_uri(), "name": "交大课表.ics",
        })
        if not response or response.get("retcode") != 0:
            return f"课表已导出到机器人电脑的 {path}，QQ 上传未确认。可从该文件直接导入日历。"
        omitted = f"另有 {missing_dates} 条排课缺少具体日期，未纳入日历。" if missing_dates else ""
        return f"已发送交大课表.ics，共 {len(meetings)} 次上课安排，可导入手机日历。{omitted}"

    async def on_message(self, ev: events.MessageEvent) -> bool:
        text = events.text_of(ev.segments).strip()
        command, *args = text.split(maxsplit=2) or [""]
        natural = re.fullmatch(r"(?:帮我|请)?(?:查一下|查询|查)\s*(20\d{2})\s*级\s*(.*?)\s*(?:的)?培养计划[。？?]?", text)
        if natural:
            command, args = "#培养计划", list(natural.groups())
        elif re.fullmatch(r"#?下(?:一)?节(?:课)?(?:在哪(?:里|儿)?)?[。？?]?", text):
            command, args = "#下一节课", []
        if command not in ("#课表状态", "#培养计划", "#课表", "#今日课表", "#下一节课", "#课前提醒", "#导出课表"):
            return False
        if command != "#培养计划":
            if not self.router.is_owner(ev.user_id):
                return True
            if ev.message_type != "private":
                await self.router.reply(ev, "请私聊机器人查看个人课表。")
                return True
        try:
            if command == "#培养计划":
                grade = args[0].removesuffix("级") if args else ""
                if not re.fullmatch(r"20[0-9]{2}", grade):
                    raise LessonsError("用法：#培养计划 2025 计算机")
                if self.router.in_cooldown(("sjtu_plans", ev.user_id), 3):
                    raise LessonsError("请稍等几秒再查询。")
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8)) as session:
                    plans = await asyncio.wait_for(fetch_plans(session, grade), timeout=22)
                lines = plan_lines(plans, grade, args[1] if len(args) == 2 else "")
            elif command == "#课表状态":
                lines = timetable_status()
            elif command == "#课前提醒":
                lines = [self._reminder_command(ev.user_id, args)]
            elif command == "#导出课表":
                if args:
                    raise LessonsError("用法：#导出课表")
                lines = [await self._export_timetable(ev.user_id)]
            elif command == "#课表":
                if args and (len(args) != 1 or not re.fullmatch(r"20[0-9]{2}-20[0-9]{2}-[1-3]", args[0])):
                    raise LessonsError("用法：#课表 或 #课表 2026-2027-1")
                if args:
                    lines = schedule_lines(await _fetch_online_lessons(ev.user_id, args[0]))
                else:
                    lessons, local = await load_effective_lessons(ev.user_id)
                    if local:
                        rows, _ = _dated_classes(lessons)
                        upcoming = [r for r in sorted(rows) if r[0].date() >= datetime.now(SHANGHAI).date()]
                        lines = timetable_status() + [f"{start:%m-%d} {_class_line(start, end, name, room)}"
                                                      for start, end, name, room in upcoming[:30]]
                        if len(upcoming) > 30:
                            lines.append("仅列最近 30 次课，完整安排请用 #导出课表。")
                        if rows and not upcoming:
                            lines.append("没有后续课程。")
                    else:
                        lines = schedule_lines(lessons)
            else:
                if args:
                    raise LessonsError(f"用法：{command}")
                lessons, from_local = await load_effective_lessons(ev.user_id)
                now = datetime.now(SHANGHAI)
                if command == "#下一节课":
                    lines = next_class_lines(lessons, now=now)
                else:
                    lines = schedule_lines(lessons, today=now.date())
                if from_local:
                    lines.extend(timetable_status())
        except LessonsError as exc:
            lines = [str(exc)]
        except (aiohttp.ClientError, OSError, TimeoutError, ValueError, KeyError, TypeError):
            lines = ["查询暂时失败，请稍后再试。"]
        for group in message_groups(lines):
            await self.router.reply(ev, self.router.build_message("\n".join(group)))
        return True
