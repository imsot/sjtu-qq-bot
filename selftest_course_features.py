"""Exercise private calendar export and persistent course reminders without QQ or school access."""

import asyncio
from contextlib import ExitStack
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from bot import events
from bot.db import DB
from bot.router import Router
from plugins import sjtu_education as edu


async def build_course_plugin(client, db):
    router = Router(client, db, SimpleNamespace(OWNER_QQ=42))
    plugin = edu.SjtuEducationPlugin()
    router.register(plugin)
    plugin._reminder_task.cancel()
    await asyncio.gather(plugin._reminder_task, return_exceptions=True)
    return plugin


async def say(plugin, client, text, *, user=42, group=None):
    client.send_action.reset_mock()
    await plugin.router.handle(events.MessageEvent(
        "group" if group else "private", user, group, 1,
        [events.Segment("text", {"text": text})], text, 99,
    ))
    if not client.send_action.called:
        return ""
    message = client.send_action.call_args.args[1]["message"]
    return events.text_of(events.parse_segments(message))


async def main():
    now = datetime(2026, 12, 7, 9, 45, tzinfo=edu.SHANGHAI)
    client = SimpleNamespace(send_action=AsyncMock(), call_action=AsyncMock(return_value={"retcode": 0}),
                             send_private_confirmed=AsyncMock(side_effect=[False, True]))
    with tempfile.TemporaryDirectory(dir=Path.cwd()) as temp, ExitStack() as connections:
        data = Path(temp)
        db_path = str(data / "bot.sqlite")
        db = DB(db_path)
        connections.callback(db._conn.close)
        timetable = data / "sjtu_timetable.txt"
        course_name = "调休课长标题" * 10 + r";测试,实验\甲"
        row = f"2026-12-07 | 10:00 | 10:45 | {course_name} | 东上院;201\n"
        timetable.write_text(row * 2 + "2026-12-07 | 10:01 | 11:00 | 后续课程 | 西区\n", encoding="utf-8")

        with (patch.object(edu, "LOCAL_TIMETABLE_PATH", timetable),
              patch.object(edu, "_fetch_online_lessons", AsyncMock()) as online,
              patch.object(edu, "datetime", wraps=datetime) as clock):
            clock.now.return_value = now
            plugin = await build_course_plugin(client, db)
            assert "已关闭" in await say(plugin, client, "#课前提醒")
            assert "请私聊" in await say(plugin, client, "#课前提醒 开启", group=100)
            assert await say(plugin, client, "#课前提醒 开启", user=43) == ""
            assert "已关闭" in await say(plugin, client, "#课前提醒 状态")
            assert "已开启" in await say(plugin, client, "#课前提醒 开启")
            assert "用法" in await say(plugin, client, "#课前提醒 无效")
            assert "来自本地课表" in await say(plugin, client, "#今日课表")
            assert "请私聊" in await say(plugin, client, "#导出课表", group=100)
            assert await say(plugin, client, "#导出课表", user=43) == ""
            client.call_action.assert_not_called()

            lessons, from_local = await edu.load_effective_lessons(42)
            assert from_local
            await plugin._send_class_reminders(42, lessons, now=now)
            await plugin._send_class_reminders(42, lessons, now=now)
            assert client.send_private_confirmed.await_count == 2
            for call in client.send_private_confirmed.await_args_list:
                assert call.args[0] == 42
                body = events.text_of(events.parse_segments(call.args[1]))
                assert "10:00–10:45" in body and "东上院;201" in body and "后续课程" not in body

            db._conn.close()
            db = DB(db_path)
            connections.callback(db._conn.close)
            plugin = await build_course_plugin(client, db)
            assert "已开启" in await say(plugin, client, "#课前提醒")
            await plugin._send_class_reminders(42, lessons, now=now)
            await plugin._send_class_reminders(42, lessons, now=now + timedelta(minutes=17))
            assert client.send_private_confirmed.await_count == 2
            assert "已关闭" in await say(plugin, client, "#课前提醒 关闭")
            await plugin._send_class_reminders(42, lessons, now=now + timedelta(minutes=1))
            assert client.send_private_confirmed.await_count == 2

            assert "已发送" in await say(plugin, client, "#导出课表")
            call = client.call_action.await_args.args
            export_path = timetable.with_suffix(".ics")
            assert call == ("upload_private_file", {"user_id": "42", "file": export_path.resolve().as_uri(), "name": "交大课表.ics"})
            ics = export_path.read_bytes()
            lines = ics.split(b"\r\n")
            assert all(len(line) <= 75 for line in lines)
            assert sum(line == b"BEGIN:VEVENT" for line in lines) == 2
            unfolded = ics.decode("utf-8").replace("\r\n ", "")
            assert "DTSTART:20261207T020000Z" in unfolded and "DTEND:20261207T024500Z" in unfolded
            assert r"\;测试\,实验\\甲" in unfolded
            assert unfolded.startswith("BEGIN:VCALENDAR\r\n") and unfolded.endswith("END:VCALENDAR\r\n")

            client.call_action.return_value = {"retcode": 100}
            assert "QQ 上传未确认" in await say(plugin, client, "#导出课表")
            assert ics == export_path.read_bytes()
            timetable.unlink()
            online.return_value = lessons
            assert await edu.load_effective_lessons(42) == (lessons, False)
            online.assert_awaited_once_with(42)
        db._conn.close()
    print("PASS: owner-only course commands, retry and restart deduplication, local/online schedule, and UTC ICS export")


if __name__ == "__main__":
    asyncio.run(main())
