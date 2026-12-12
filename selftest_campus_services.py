"""离线覆盖校车日历、分区空位和自习室开放安排。"""

import unittest
from datetime import date, datetime
from unittest.mock import AsyncMock

from bot import events
from bot.router import Router
from plugins import campus_services as campus


def today(hour=15):
    return datetime(2026, 12, 10, hour, 5, tzinfo=campus.SHANGHAI)


class CampusRulesTest(unittest.TestCase):
    def test_commute_uses_school_day_type_and_destination(self):
        schedule = {"name": "学期中-周一到周五", "departures": [
            {"time": "18:00"}, {"time": "08:00"}, {"time": "17:00"},
        ]}
        holiday = {"name": "节假/双休日", "departures": [{"time": "19:00"}]}
        lines = {"lines": [
            {"from": "闵行校区", "to": "徐汇校区", "schedules": [holiday, schedule]},
            {"from": "闵行校区", "to": "田林", "schedules": [holiday, schedule]},
        ]}
        stage = {"type": 1, "date": "2026-12-10"}
        label, trips = campus._next_commute(lines, "徐汇", stage, today())
        self.assertEqual(label, "学期中")
        self.assertEqual([t[0].strftime("%H:%M") for t in trips], ["17:00", "18:00"])
        stage["type"] = 3
        _, trips = campus._next_commute(lines, "徐汇", stage, today())
        self.assertEqual([t[0].strftime("%H:%M") for t in trips], ["19:00"])
        stage["date"] = "2026-12-09"
        with self.assertRaises(campus.CampusDataError):
            campus._next_commute(lines, "徐汇", stage, today())

    def test_cet_closure_and_term_expiry(self):
        normal = campus._study_rooms(["东上院"], today())
        self.assertIn("长条桌教室 201、202", normal)
        self.assertIn("阶梯教室 115、215、315、415 ｜ 到 24:00", normal)
        exam_day = campus._study_rooms(["2026-12-12", "东上院"], today())
        self.assertIn("东上院 · 19:00 起恢复", exam_day)
        self.assertIn(campus.ROOM_CET_NOTICE, exam_day)
        self.assertNotIn("四六级", campus._study_rooms(["徐汇", "2026-12-12"], today()))
        self.assertIn("西区下院临时开放", campus._study_rooms(["闵行", "2026-12-12"], today()))
        self.assertIn("超出", campus._study_rooms(["东上院", "2027-01-18"], today()))
        self.assertEqual(campus._study_rooms(["2026-12-32"], today()), campus.ROOM_USAGE)

    def test_library_exam_window(self):
        self.assertIn("07:30–23:30", campus._library_hours("包玉刚", date(2026, 12, 21)))
        self.assertIn("08:00–22:30", campus._library_hours("主馆", date(2027, 1, 15)))
        self.assertIn(campus.TDL_HOURS, campus._library_hours("李政道", date(2026, 12, 21)))


class CampusCommandTest(unittest.IsolatedAsyncioTestCase):
    async def test_shuttle_timetable_when_monitor_has_no_vehicles(self):
        plugin = campus.CampusServicesPlugin()
        plugin._get = AsyncMock(side_effect=[
            [{"id": 59, "station": {"name": "包玉刚图书馆", "station_code": "5124-113"}}],
            {"time": "15:32", "execution_date": "2026-12-10"},
            [],
        ])
        reply = await plugin._shuttle(None, "包玉刚", 0)
        self.assertIn("计划时间 12-10 15:32", reply)
        self.assertIn("暂未取得实时车辆数据", reply)

    async def test_library_seat_only_query_and_source_failure(self):
        plugin = campus.CampusServicesPlugin()
        area = {"name": "闵行-包玉刚馆", "remainCount": 8, "totalCount": 14, "children": [
            {"name": "三楼", "remainCount": 8, "totalCount": 14, "children": [
                {"name": "A区", "remainCount": 8, "totalCount": 14},
            ]},
        ]}
        plugin._get = AsyncMock(return_value=[area])
        reply = await plugin._library(None, ["空位", "包玉刚"], today())
        self.assertIn("A区 ｜ 可预约空位 8/14", reply)
        self.assertNotIn("在馆人数暂不可用", reply)
        plugin._get.assert_awaited_once()
        plugin._get = AsyncMock(side_effect=[
            TimeoutError(),
            {"numbers": [{"areaName": "包玉刚图书馆", "inCounter": 110}]},
        ])
        reply = await plugin._library(None, ["包玉刚"], today())
        self.assertIn("可预约空位暂无数据 ｜ 在馆 110 人", reply)

    async def test_router_uses_public_command_and_text_segments(self):
        client = AsyncMock()
        router = Router(client, None, None)
        router.register(campus.CampusServicesPlugin())
        text = "#空教室 东上院 2026-12-12"
        await router.handle(events.MessageEvent("group", 11, 22, 3, [events.Segment(
            "text", {"text": text},
        )], text, 99))
        action, payload = client.send_action.await_args.args
        self.assertEqual(action, "send_group_msg")
        self.assertEqual(payload["group_id"], 22)
        self.assertIn("19:00 起恢复", payload["message"][0]["data"]["text"])


if __name__ == "__main__":
    unittest.main()
