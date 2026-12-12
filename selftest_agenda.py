"""离线验证今日行程命令、早报设置、断线重试和日期去重。"""

import asyncio
from contextlib import suppress
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from bot import events
from bot.db import DB
from bot.router import Router
from bot.sjtu_oauth import LessonsError
from plugins import agenda
from plugins.agenda import AgendaPlugin, agenda_briefing_time
from plugins.deadlines import Deadline, SHANGHAI, save_snapshot

OWNER = 10002
NOW = datetime(2026, 12, 10, 9, 30, tzinfo=SHANGHAI)


class FrozenDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW.astimezone(tz) if tz else NOW.replace(tzinfo=None)


class FakeClient:
    def __init__(self):
        self.ws = SimpleNamespace(closed=False)
        self.replies = []
        self.briefings = []
        self.accept_briefing = True

    async def send_action(self, action, params):
        self.replies.append(events.text_of(events.parse_segments(params["message"])))
        return True

    async def send_private_confirmed(self, user_id, message):
        assert user_id == OWNER
        self.briefings.append(events.text_of(events.parse_segments(message)))
        return self.accept_briefing


def lessons_fixture():
    def meeting(start):
        return {
            "schedule": {"start": start.timestamp(), "finish": (start + timedelta(hours=2)).timestamp()},
            "classroom": {"name": "东上院 101"},
        }

    return [{
        "name": "数值分析",
        "classes": [meeting(NOW.replace(hour=14)), meeting(NOW + timedelta(days=1))],
    }]


async def setup(db, client):
    cfg = SimpleNamespace(OWNER_QQ=OWNER, MORNING_GREET_TIME="09:15")
    router = Router(client, db, cfg)
    plugin = AgendaPlugin()
    router.register(plugin)
    plugin._briefing_task.cancel()
    with suppress(asyncio.CancelledError):
        await plugin._briefing_task
    return router, plugin


async def query(router, client, text, *, sender=OWNER, group=None):
    client.replies.clear()
    ev = events.MessageEvent(
        "group" if group else "private", sender, group, 1,
        [events.Segment("text", {"text": text})], text, 10001,
    )
    await router.handle(ev)
    return client.replies[-1] if client.replies else None


async def main():
    with TemporaryDirectory() as folder:
        path = str(Path(folder) / "qq.db")
        db = DB(path)
        client = FakeClient()
        router, plugin = await setup(db, client)
        loader = AsyncMock(return_value=(lessons_fixture(), True))
        with patch.object(agenda.sjtu_education, "load_effective_lessons", loader), \
                patch.object(agenda, "datetime", FrozenDatetime):
            save_snapshot(db, "canvas", [
                Deadline(NOW.replace(hour=20).timestamp(), "作业 1", "数值分析"),
                Deadline((NOW + timedelta(days=1)).timestamp(), "明天再写"),
            ], partial=True)
            save_snapshot(db, "academic", [Deadline(NOW.replace(hour=17).timestamp(), "志愿服务", "报名开始")])
            db._conn.execute("UPDATE deadline_snapshots SET updated_at=0 WHERE source='academic'")
            db.add_reminder(f"private:{OWNER}", NOW.replace(hour=22).timestamp(), "还书", str(OWNER))
            db.add_reminder("private:10003", NOW.replace(hour=22).timestamp(), "别人的提醒", "10003")
            db.create_checklist(OWNER, "期末复习", ["做习题"], deadline="2026-12-10 22:00")
            completed = db.create_checklist(OWNER, "已完成清单", ["交作业"])
            db.set_checklist_item(OWNER, completed, 1, True)
            db.create_checklist(10003, "别人的清单", ["做习题"])
            reply = await query(router, client, "#今日行程")
            assert "今日课程 · 1 节" in reply and "14:30–16:30" in reply and "东上院 101" in reply
            assert "下一节" in reply and "报名开始" in reply
            assert reply.index("志愿服务") < reply.index("作业 1") < reply.index("还书")
            assert "期末复习" in reply and "可能过期" in reply and "部分课程未同步" in reply
            assert all(hidden not in reply for hidden in ("明天再写", "别人的", "已完成清单"))
            assert await query(router, client, "#今日行程", sender=10003) is None
            assert "请私聊" in await query(router, client, "#今日行程", group=20001)

            loader.side_effect = LessonsError("模拟课表接口故障")
            reply = await query(router, client, "#今日行程")
            assert "课表暂时不可用" in reply and "作业 1" in reply
            loader.side_effect = None

            assert agenda_briefing_time(db, OWNER) is None
            assert "09:15" in await query(router, client, "#行程早报")
            assert "已开启" in await query(router, client, "#行程早报 开")
            assert agenda_briefing_time(db, OWNER) == "09:15"
            assert "08:30" in await query(router, client, "#行程早报 08:30")
            await query(router, client, "#行程早报 25:00")
            assert agenda_briefing_time(db, OWNER) == "08:30"
            assert "已关闭" in await query(router, client, "#行程早报 关")
            assert agenda_briefing_time(db, OWNER) is None
            assert "08:30" in await query(router, client, "#行程早报 开")

            await plugin._send_briefing_if_due(NOW.replace(hour=8, minute=29))
            client.ws.closed = True
            await plugin._send_briefing_if_due(NOW)
            assert not client.briefings
            client.ws.closed = False
            client.accept_briefing = False
            await plugin._send_briefing_if_due(NOW)
            assert len(client.briefings) == 1
            assert db.feature_value(f"agenda:{OWNER}", "last_sent") is None
            client.accept_briefing = True
            await plugin._send_briefing_if_due(NOW + timedelta(minutes=1))
            assert len(client.briefings) == 2 and "行程早报" in client.briefings[-1]
            db._conn.close()

            reopened = DB(path)
            try:
                _, restarted = await setup(reopened, client)
                assert agenda_briefing_time(reopened, OWNER) == "08:30"
                await restarted._send_briefing_if_due(NOW + timedelta(minutes=2))
                await restarted._send_briefing_if_due(NOW + timedelta(days=1, hours=3))
                assert len(client.briefings) == 2
                await restarted._send_briefing_if_due(NOW + timedelta(days=2))
                assert len(client.briefings) == 3
            finally:
                reopened._conn.close()

    print("PASS: agenda commands, isolation, source fallback, daily window, retries and restart persistence")


if __name__ == "__main__":
    asyncio.run(main())
