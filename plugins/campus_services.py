"""交大公开校园服务查询。所有请求只读，无需校园账号。"""

import asyncio
import json
import logging
import re
import time
from datetime import date, datetime, time as clock_time, timedelta

import aiohttp

from bot import events
from bot.router import Plugin
from plugins.deadlines import SHANGHAI

log = logging.getLogger("campus_services")

LIBRARY_HOURS = "https://old.lib.sjtu.edu.cn/f/content/content.shtml?id=1858"
LIBRARY_NEWS = "https://old.lib.sjtu.edu.cn/f/content/list.shtml?Lid=3"
LIBRARY_SEATS = "https://libseat.sjtu.edu.cn"
LIBRARY_PEOPLE = "https://zgrstj.lib.sjtu.edu.cn/index-m.html"
LIBRARY_AREAS_API = f"{LIBRARY_SEATS}/ic-web/openApi/seat/area"
LIBRARY_COUNT_API = "https://zgrstj.lib.sjtu.edu.cn/cp?callback=CountPerson"
TDL_HOURS = "https://tdllib.sjtu.edu.cn/fw/tsg.htm"
BUS_API = "https://campuslife.sjtu.edu.cn/api/v1"
BUS_SITE = "https://bus.sjtu.edu.cn/"
BUS_BOOKING = "https://commuterbus.sjtu.edu.cn/bus-appointment"
ROOM_ANNOUNCEMENTS = "https://etc.sjtu.edu.cn/"
ROOM_FALL_NOTICE = "https://etc.sjtu.edu.cn/opennews963.html"
ROOM_CET_NOTICE = "https://etc.sjtu.edu.cn/opennews975.html"
ROOM_QUERY = "https://ids.sjtu.edu.cn/"

from plugins.academic_calendar import (
    FALL_START, FALL_END, CET_DAY, CET_BUILDINGS, ROOMS, ROOM_CAMPUSES, ROOM_ALIASES,
)

LIBRARIES = {
    "主馆": ("主馆", "新图"),
    "包玉刚": ("包玉刚", "包图"),
    "李政道": ("李政道", "李图"),
    "徐汇社科": ("徐汇", "社科"),
}
INTERCAMPUS_ROUTES = {("徐汇", "闵行"): 1, ("闵行", "徐汇"): 2}
SHUTTLE_LINE = "918484"
BUS_DAY_RULES = {1: "学期中", 2: "节假", 3: "节假", 4: "寒暑假", 5: "寒暑假"}
BUS_DIRECTIONS = {"顺时针": 0, "顺向": 0, "逆时针": 1, "逆向": 1}
BUS_USAGE = "发「#校车 闵行 徐汇」查跨校区班车，或「#校车 包玉刚 顺时针」查校内巴士。"
ROOM_USAGE = "用法：#自习室 [楼栋或校区] [今天、明天或 YYYY-MM-DD]"


class CampusDataError(Exception):
    """公开服务没有给出可用结果。"""


def _library_name(value):
    return next((name for name, aliases in LIBRARIES.items()
                 if any(alias in value for alias in aliases)), None)


def _library_hours(name, day):
    if name == "李政道":
        return f"阅览与展览开放时间见馆方当日公示：{TDL_HOURS}"
    exam_start = FALL_START + timedelta(weeks=14)
    exam_end = FALL_START + timedelta(weeks=17, days=3)
    extra = "；包玉刚图书馆联楼24小时开放" if name == "包玉刚" else ""
    if exam_start <= day <= exam_end:
        return f"按本学期考试季常规安排 07:30–23:30{extra}，临时变动见馆方通知。"
    return f"常规开放 08:00–22:30{extra}，节假日与临时变动见馆方通知。"


def _seats_label(area):
    remaining, total = area.get("remainCount"), area.get("totalCount")
    if not isinstance(remaining, int) or not isinstance(total, int) or not 0 <= remaining <= total:
        return "可预约空位暂无数据"
    return f"可预约空位 {remaining}/{total}"


def _next_commute(departures, destination, stage, now):
    schedule_name = BUS_DAY_RULES.get(stage.get("type"))
    if not schedule_name or stage.get("date") != now.date().isoformat():
        raise CampusDataError("学校尚未返回今天的班次类型。")
    rides = set()
    for line in departures.get("lines", []):
        stop = line["from"]
        if destination not in line["to"]:
            continue
        for schedule in line["schedules"]:
            if schedule_name not in schedule["name"]:
                continue
            for bus in schedule.get("departures", []):
                departure = clock_time.fromisoformat(bus["time"])
                if departure >= now.time():
                    rides.add((departure, stop, bus.get("remark") or ""))
    return schedule_name, sorted(rides)


def _room_selection(args, today):
    day, place = today, ""
    explicit_date = False
    for arg in args:
        if arg in ("今日", "今天", "明日", "明天") or re.fullmatch(r"\d{4}-\d{2}-\d{2}", arg):
            if explicit_date:
                raise ValueError(ROOM_USAGE)
            day = (today + timedelta(days=arg in ("明日", "明天"))
                   if arg in ("今日", "今天", "明日", "明天") else date.fromisoformat(arg))
            explicit_date = True
        elif not place:
            place = arg.removesuffix("校区")
        else:
            raise ValueError(ROOM_USAGE)
    return day, ROOM_ALIASES.get(place, place)


def _study_rooms(args, now):
    try:
        day, place = _room_selection(args, now.date())
    except ValueError:
        return ROOM_USAGE
    if not FALL_START <= day <= FALL_END:
        return (f"{day:%Y-%m-%d} 超出已收录的 2026 年秋季开放安排。"
                f"请查教育技术中心最新公告。\n{ROOM_ANNOUNCEMENTS}")
    buildings = (ROOM_CAMPUSES[place] if place in ROOM_CAMPUSES else
                 (place,) if place else tuple(ROOMS))
    lines = [f"🏫 {day:%m-%d} 官方自习室开放安排"]
    if day == CET_DAY and (place != "徐汇" and place not in ROOM_CAMPUSES["徐汇"]):
        closed = "、".join(CET_BUILDINGS)
        lines.append(f"四六级临时调整：{closed}暂停开放，19:00 起恢复原安排。")
        if "下院" in buildings:
            lines.append("西区下院临时开放空闲教室，阶梯教室到 24:00，其他教室到 22:00。")
        lines.append(f"临时公告 {ROOM_CET_NOTICE}")
    for building in buildings:
        if building not in ROOMS:
            lines.append(f"{building}没有列在本学期公开自习室清单。")
            continue
        if day == CET_DAY and building in CET_BUILDINGS:
            lines.append(f"【{building} · 19:00 起恢复】")
        else:
            lines.append(f"【{building}】")
        for end, category, rooms in ROOMS[building]:
            label = f"{category}教室 " if category else ""
            lines.append(f"{label}{rooms} ｜ 到 {end}")
    lines.extend(("以上为校方开放安排，实际空闲状态请看教学楼信息系统。",
                  f"开放公告 {ROOM_FALL_NOTICE}", f"最新通知 {ROOM_ANNOUNCEMENTS}", f"教室查询 {ROOM_QUERY}"))
    return "\n".join(lines)


class CampusServicesPlugin(Plugin):
    COMMANDS = (
        ("#图书馆", "[空位] [馆名]", False, "查在馆人数、可预约空位和开放时间"),
        ("#校车", "<出发校区 到达校区|站点 顺时针/逆时针>", False, "查班车或校园巴士下一班"),
        ("#自习室", "[楼栋或校区] [今天|明天|日期]", False, "查校方公布的自习室开放安排"),
        ("#空教室", "[楼栋或校区] [今天|明天|日期]", False, "查看官方自习室安排及教室查询入口"),
    )

    def __init__(self):
        super().__init__()
        self._cache = {}
        self._locks = {}

    async def _get(self, session, url, *, ttl, jsonp=False):
        # 同一个公开资源的并发查询只发一次请求。
        async with self._locks.setdefault(url, asyncio.Lock()):
            cached = self._cache.get(url)
            if cached and time.monotonic() < cached[0]:
                return cached[1]
            async with session.get(url) as response:
                response.raise_for_status()
                if jsonp:
                    text = await response.text()
                    match = re.fullmatch(r"\s*CountPerson\((.*)\);?\s*", text, re.DOTALL)
                    if not match:
                        raise CampusDataError("图书馆人数响应格式有变化。")
                    payload = json.loads(match[1])
                else:
                    envelope = await response.json(content_type=None)
                    if envelope.get("code") != 0 or "data" not in envelope:
                        raise CampusDataError("学校服务没有返回数据。")
                    payload = envelope["data"]
            self._cache[url] = (time.monotonic() + ttl, payload)
            return payload

    async def _library(self, session, args, now):
        seats_only = "空位" in args
        target = " ".join(arg for arg in args if arg != "空位").strip()
        name = _library_name(target) if target else None
        if target and not name:
            return "可查主馆、包玉刚、李政道和徐汇社科。示例：#图书馆 空位 包玉刚"

        requests = [self._get(session, LIBRARY_AREAS_API, ttl=45)]
        if not seats_only:
            requests.append(self._get(session, LIBRARY_COUNT_API, ttl=60, jsonp=True))
        areas, *people_results = await asyncio.gather(*requests, return_exceptions=True)
        counts = people_results[0] if people_results else None
        if not isinstance(areas, list):
            areas = []
        counts = counts if isinstance(counts, dict) else {}
        available = {_library_name(area["name"]): area for area in areas}
        patrons = {_library_name(area["areaName"]): area.get("inCounter")
                   for area in counts.get("numbers", [])}
        lines = ["📚 交大图书馆"]
        for branch in (name,) if name else LIBRARIES:
            area = available.get(branch, {})
            people = patrons.get(branch)
            occupancy = f" ｜ 在馆 {people} 人" if isinstance(people, int) else ""
            lines.append(f"{branch} ｜ {_seats_label(area)}{occupancy}")
            if name:
                for floor in area.get("children", []):
                    lines.append(f"· {floor['name']} ｜ {_seats_label(floor)}")
                    for zone in floor.get("children", []):
                        lines.append(f"  {zone['name']} ｜ {_seats_label(zone)}")
                lines.append(_library_hours(branch, now.date()))
        if not seats_only and not patrons:
            lines.append("在馆人数暂不可用。")
        if counts.get("timestamp"):
            stamp = datetime.fromtimestamp(counts["timestamp"] / 1000, SHANGHAI)
            lines.append(f"在馆人数更新于 {stamp:%m-%d %H:%M}")
        if areas:
            lines.append("空位以预约系统当前返回结果为准。")
        lines.extend((f"选座入口 {LIBRARY_SEATS}", f"开放时间 {LIBRARY_HOURS}", f"馆方最新通知 {LIBRARY_NEWS}"))
        if not seats_only and not patrons:
            lines.append(f"馆方在馆人数页面 {LIBRARY_PEOPLE}")
        return "\n".join(lines)

    async def _commute(self, session, origin, destination, now):
        route_id = INTERCAMPUS_ROUTES[origin, destination]
        stage, departures = await asyncio.gather(
            self._get(session, f"{BUS_API}/curStage", ttl=30),
            self._get(session, f"{BUS_API}/commute/timetable/{route_id}", ttl=120),
        )
        schedule, rides = _next_commute(departures, destination, stage, now)
        lines = [f"🚌 {origin} → {destination} ｜ {now:%m-%d} {schedule}"]
        if rides:
            for departure, stop, remark in rides[:3]:
                note = f"（{remark}）" if remark else ""
                lines.append(f"{departure:%H:%M} 计划发车 ｜ {stop}{note}")
        else:
            lines.append("今天没有查到后续的计划班次。")
        lines.extend((f"智慧交通 {BUS_SITE}", f"学生预约入口 {BUS_BOOKING}"))
        return "\n".join(lines)

    async def _shuttle(self, session, station_name, direction):
        base = f"{BUS_API}/shuttle/{SHUTTLE_LINE}/{direction}"
        stations = await self._get(session, f"{base}/stations", ttl=300)
        matches = [entry for entry in stations if station_name in entry["station"]["name"]]
        exact = [entry for entry in matches if entry["station"]["name"] == station_name]
        matches = exact or matches
        if len(matches) != 1:
            names = "、".join(entry["station"]["name"] for entry in matches[:6])
            return (f"找到多个站点：{names}。请用完整站名。"
                    if matches else f"没有查到站点「{station_name}」。站点列表见 {BUS_SITE}")
        entry = matches[0]
        station = entry["station"]
        sid, code = entry["id"], station["station_code"]
        if not isinstance(sid, int) or not re.fullmatch(r"[A-Za-z0-9-]+", code):
            raise CampusDataError("站点编码格式有变化。")
        scheduled, vehicles = await asyncio.gather(
            self._get(session, f"{base}/timetable/{sid}/next", ttl=15),
            self._get(session, f"{base}/monitor/station/{code}", ttl=10),
            return_exceptions=True,
        )
        lines = [f"🚌 {station['name']} ｜ {'逆时针' if direction else '顺时针'}"]
        if isinstance(scheduled, dict) and scheduled.get("time") and scheduled.get("execution_date"):
            day = date.fromisoformat(scheduled["execution_date"])
            at = clock_time.fromisoformat(scheduled["time"])
            lines.append(f"下一班计划时间 {day:%m-%d} {at:%H:%M}")
        else:
            lines.append("暂未查到下一班计划时间。")
        if isinstance(vehicles, list) and vehicles:
            lines.append(f"站点监控返回 {len(vehicles)} 辆车，位置请看智慧交通。")
        else:
            lines.append("暂未取得实时车辆数据。")
        lines.append(f"智慧交通 {BUS_SITE}")
        return "\n".join(lines)

    async def _bus(self, session, args, now):
        if len(args) != 2:
            return BUS_USAGE
        first, second = args
        campuses = first.removesuffix("校区"), second.removesuffix("校区")
        if campuses in INTERCAMPUS_ROUTES:
            return await self._commute(session, *campuses, now)
        if second in BUS_DIRECTIONS:
            return await self._shuttle(session, first, BUS_DIRECTIONS[second])
        return BUS_USAGE

    async def on_message(self, ev: events.MessageEvent) -> bool:
        command, *args = events.text_of(ev.segments).split() or [""]
        if command == "#空教室":
            command = "#自习室"
        if command not in ("#图书馆", "#校车", "#自习室"):
            return False
        if self.router.in_cooldown((command, ev.user_id), 2):
            await self.router.reply(ev, "请稍等两秒再查。")
            return True
        now = datetime.now(SHANGHAI)
        if command == "#自习室":
            reply = _study_rooms(args, now)
        else:
            try:
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=6)) as session:
                    reply = await (self._library(session, args, now) if command == "#图书馆"
                                   else self._bus(session, args, now))
            except (aiohttp.ClientError, TimeoutError, ValueError, AttributeError, KeyError, TypeError,
                    CampusDataError) as exc:
                log.warning("%s 查询未完成 (%s)", command, type(exc).__name__)
                source = LIBRARY_SEATS if command == "#图书馆" else BUS_SITE
                reply = f"学校查询服务暂不可用，请稍后再试。\n官方入口 {source}"
        await self.router.reply(ev, self.router.build_message(reply))
        return True
