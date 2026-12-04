"""离线验证截止清单的采集、存储及 QQ 命令入口。"""
import asyncio
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from bot import events
from bot.db import DB
from bot.router import Router
from plugins.aihaoke import AihaokePlugin
from plugins.canvas import CanvasPlugin
from plugins.deadlines import Deadline, DeadlinePlugin, SHANGHAI, _period_bounds, save_snapshot
from plugins.sjtu_academic import SjtuAcademicPlugin


class FakeClient:
    def __init__(self):
        self.sent = []

    async def send_action(self, action, params):
        self.sent.append((action, params))
        return True


async def query(router, client, text, *, owner=10002, group=None):
    client.sent.clear()
    message = events.MessageEvent(
        "group" if group else "private", owner, group, 1,
        [events.Segment("text", {"text": text})], text, 10001,
    )
    await router.handle(message)
    if client.sent:
        payload = client.sent[-1][1]["message"]
        return events.text_of(events.parse_segments(payload))
    return None


async def main():
    now = datetime.now(SHANGHAI)
    target = (now + timedelta(days=1)).replace(hour=12, minute=0, second=0, microsecond=0)
    earlier = target - timedelta(hours=1)
    later = target + timedelta(hours=1)
    owner = "10002"
    with tempfile.TemporaryDirectory() as folder:
        db_path = str(Path(folder) / "qq.db")
        db = DB(db_path)
        db.add_reminder("private:" + owner, later.timestamp(), "还书", owner)
        db.add_reminder("private:10003", later.timestamp(), "其他人的提醒", "10003")

        canvas = CanvasPlugin()
        task = {
            "_course": 1, "name": "未交作业", "html_url": "https://example.invalid/assignment",
            "due_at": target.isoformat(),
        }
        canvas_items = canvas._deadline_items(
            {1: "课程 A"},
            [task, {**task, "name": "已提交", "submission": {"workflow_state": "submitted"}}],
        )
        assert len(canvas_items) == 1
        save_snapshot(db, "canvas", canvas_items + canvas_items)

        haoke = AihaokePlugin()
        required = {
            "_course": 2, "taskName": "必做练习", "requireFlag": 1,
            "endTime": earlier.strftime("%Y-%m-%d %H:%M:%S"),
        }
        haoke_items = haoke._deadline_items({2: "课程 B"}, [
            required, {**required, "taskName": "选做", "requireFlag": 0},
            {**required, "taskName": "已完成", "doneFlag": 1},
            {**required, "taskName": "无截止", "endTime": "9999-12-31 23:59:59"},
        ])
        assert len(haoke_items) == 1 and haoke_items[0].due_at == earlier.timestamp()
        save_snapshot(db, "aihaoke", haoke_items, partial=True)

        activity = SjtuAcademicPlugin._deadline_items([
            {"activity_id": 3, "name": "志愿活动", "registration_time": [
                target.strftime("%Y-%m-%d %H:%M:%S"), later.strftime("%Y-%m-%d %H:%M:%S"),
            ]},
            {"activity_id": 4, "name": "无报名时间", "registration_time": [None, None]},
        ], "https://example.invalid")
        assert [entry.context for entry in activity] == ["报名开始", "报名截止"]
        save_snapshot(db, "academic", activity)
        db._conn.close()

        reopened = DB(db_path)
        client = FakeClient()
        router = Router(client, reopened, SimpleNamespace(OWNER_QQ=int(owner)))
        plugin = DeadlinePlugin()
        router.register(plugin)
        reply = await query(router, client, "#截止 明天")
        assert reply.count("未交作业") == 1
        assert reply.index("必做练习") < reply.index("未交作业") < reply.index("还书")
        assert "课程 A" in reply and "部分课程未同步" in reply
        assert "报名开始" in reply and "报名截止" in reply
        assert "example.invalid/assignment" in reply and "其他人的提醒" not in reply
        today = await query(router, client, "#截止 今天")
        assert "未交作业" not in today
        assert await query(router, client, "#截止", owner=10003) is None
        assert "请私聊" in await query(router, client, "#截止", group=20001)
        assert "用法" in await query(router, client, "#截止 本周 0")
        assert "用法" in await query(router, client, "#截止 不存在")
        assert "共 1 页" in await query(router, client, "#截止 明天 2")

        reopened._conn.execute("UPDATE deadline_snapshots SET updated_at=0 WHERE source='academic'")
        save_snapshot(reopened, "canvas", [Deadline(target.timestamp(), f"作业 {n:02d}") for n in range(11)])
        second = await query(router, client, "#截止 明天 2")
        assert "第 2/2 页" in second and "可能过期" in second and "未交作业" not in second
        reopened._conn.close()

    sunday = datetime(2026, 12, 6, 22, 30, tzinfo=SHANGHAI)
    _, end = _period_bounds("本周", sunday)
    assert datetime.fromtimestamp(end, SHANGHAI) == datetime(2026, 12, 7, tzinfo=SHANGHAI)
    print("PASS: three adapters, persistence, sorting, ranges, pagination, freshness, and privacy")


if __name__ == "__main__":
    asyncio.run(main())
