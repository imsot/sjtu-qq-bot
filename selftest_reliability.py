"""Regression tests use fake transports, in-memory or temporary storage only."""
import asyncio
import json
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from bot.client import OneBotClient
from bot.db import DB
from bot.events import MessageEvent, Segment
from bot.instance import instance_lock
from bot.router import Router, Plugin
from plugins import aihaoke, canvas, sjtu_academic as academic
from plugins.health import HealthPlugin
from plugins.remind import RemindPlugin, parse_remind, fmt_time


def event(text, group=None):
    return MessageEvent("group" if group else "private", 42, group, 1,
                        [Segment("text", {"text": text})], text, 99)


class Reliability(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.path = str(self.root / "test.db")
        self.client = OneBotClient("ws://127.0.0.1:0")
        self.client.call_action = AsyncMock(return_value={"retcode": 0})
        self.client.send_action = AsyncMock()
        self.open_db()

    def open_db(self):
        self.db = self.client.db = DB(self.path)
        self.addCleanup(self.db._conn.close)
        self.router = Router(self.client, self.db, SimpleNamespace(OWNER_QQ=42))
        self.remind = RemindPlugin()
        Plugin.setup(self.remind, self.router)
        self.router.plugins.append(self.remind)
        self.router.register(HealthPlugin())

    def test_clock(self):
        self.assertTrue(fmt_time(parse_remind("明晚8点 提交")[0]).endswith("20:00"))
        self.assertTrue(fmt_time(parse_remind("明晚八点 提交")[0]).endswith("20:00"))
        for value in ("25点", "8点67分", "99:20"):
            self.assertIsNone(parse_remind(value)[0])

    async def test_private(self):
        self.db.add_reminder("private:42", time.time()+30, "secret", "42")
        for command in ("#我的提醒", "#提醒 1分钟 secret", "#取消提醒 1", "#系统状态"):
            await self.router.handle(event(command, 123))
            self.assertNotIn("secret", str(self.client.send_action.await_args))
            self.assertIn("私聊", str(self.client.send_action.await_args))
        self.assertEqual(len(self.db.list_reminders("42")), 1)
        await self.router.handle(event("#系统状态"))
        self.assertIn("24 小时", str(self.client.send_action.await_args))

    async def test_disconnect_restart(self):
        self.db.add_reminder("private:42", time.time()-2, "test", "42")
        await self.remind._fire_due()
        self.assertEqual(len(self.db.list_reminders("42")), 1)
        self.db._conn.close()
        self.open_db()
        self.client.ws = object()
        await self.remind._fire_due()
        self.client.call_action.assert_not_called()
        with patch("time.time", return_value=time.time()+30):
            await self.remind._fire_due()
            await self.remind._fire_due()
        self.assertFalse(self.db.list_reminders("42"))
        self.client.call_action.assert_awaited_once()
        self.assertEqual(self.db.delivery_stats()[1]["confirmed"], 1)

    async def test_unknown_and_expiry(self):
        self.client.ws = object()
        self.client.call_action.return_value = None
        stamp = time.time()
        for offset in (0, 30, 100, 240, 500):
            with patch("time.time", return_value=stamp+offset):
                self.assertFalse(await self.client.deliver(42, "test", source="test", key="once", expires=stamp+400))
        self.assertEqual(self.client.call_action.await_count, 3)
        self.assertTrue(self.db.delivery_expired("once"))

    async def test_academic(self):
        plugin = academic.SjtuAcademicPlugin()
        Plugin.setup(plugin, self.router)
        start = datetime.now()+timedelta(minutes=8)
        path = self.root / "state.json"
        record = {"aid": "9", "reg_start": start.strftime("%Y-%m-%d %H:%M:%S")}
        path.write_text(json.dumps({"collected": {"9": record}}), "utf8")
        with patch.object(academic, "STATE_PATH", path):
            self.assertEqual(await plugin.tick_reminders(), 0)
            self.assertNotIn("sent",json.loads(path.read_text("utf8"))["collected"]["9"])
            self.client.ws = object()
            with patch("time.time", return_value=time.time()+50):
                self.assertEqual(await plugin.tick_reminders(), 1)
                self.assertEqual(await plugin.tick_reminders(), 0)
            updated = json.loads(path.read_text("utf8"))["collected"]["9"]
            self.assertEqual(updated["sent"], {"m10": True})
            self.assertEqual(set(updated["skipped"]), {"h1","d1"})

    async def test_canvas_replay(self):
        plugin = canvas.CanvasPlugin()
        Plugin.setup(plugin, self.router)
        plugin._push = AsyncMock(return_value=True)
        children = [{"id": 4, "type": "File", "title": "existing"}]

        async def fetch(session, base, path, params=None):
            if path.endswith("/users/self"):
                return [{}], None
            if path.endswith("/courses"):
                return [{"id": 1}], None
            if path.endswith("/modules"):
                return [{"id": 3, "items": children}], None
            self.fail(path)

        plugin._get = fetch
        with patch.multiple(canvas, CONFIG_PATH=str(self.root/"fixture.json"),
                            STATE_PATH=str(self.root/"state.json"), SLEEP_BETWEEN_MSGS=0):
            canvas._save_json(canvas.CONFIG_PATH, {"token": "fixture",
                "watch": dict(assignments=False, grades=False, announcements=False)})
            await plugin._check_inner()
            await plugin._check_inner()
            self.assertEqual(plugin._push.await_count, 1)
            children.append({"id": 5, "type": "File", "title": "new"})
            await plugin._check_inner()
            self.assertEqual(plugin._push.await_count, 2)

    async def test_haoke(self):
        plugin = aihaoke.AihaokePlugin()
        Plugin.setup(plugin, self.router)
        plugin._post = AsyncMock(side_effect=[({},None), ({"teachClassResponseList":[{"classId":1}]},None),
                                              ([], "network")])
        plugin._maybe_proactive_refresh = AsyncMock()
        state = {"seeded":True, "last_ok":1}
        with patch.object(aihaoke,"_load_json",side_effect=[{"token":"fixture","courses":[1]},state]), \
                patch.object(aihaoke,"_save_json"):
            self.assertIn("失败",await plugin._check_inner())
            self.assertEqual(state["last_ok"],1)
            self.assertIsNone(plugin._last_tasks)
        plugin._push = AsyncMock(return_value=True)
        plugin._render_deadline = Mock(return_value="test")
        task = dict(_course=1, taskId=2, requireFlag=0,
                    endTime=(datetime.now()+timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S"))
        with patch.object(aihaoke,"SLEEP_BETWEEN_MSGS",0):
            await plugin._check_deadlines({},[task],state)
            plugin._push.assert_not_called()
            state["deadlines"] = {"1_2":{"due":"2025-01-01 12:00","w2":True}}
            task["requireFlag"] = 1
            await plugin._check_deadlines({},[task],state)
            plugin._push.assert_awaited_once()

    async def test_parallel(self):
        release, other, done = asyncio.Event(), asyncio.Event(), asyncio.Event()
        observed = []

        async def handle(ev):
            if ev.raw == "first":
                await release.wait()
            observed.append(ev.raw)
            if ev.raw == "other":
                other.set()
            if ev.raw == "second":
                done.set()

        self.client.on_event = handle
        for ev in (event("first"), event("second"), event("other", 8)):
            self.client._events.put_nowait(ev)
        dispatcher = asyncio.create_task(self.client._dispatch_events())
        try:
            await asyncio.wait_for(other.wait(), 1)
            self.assertEqual(observed, ["other"])
            release.set()
            await asyncio.wait_for(done.wait(), 1)
            self.assertEqual(observed[-2:], ["first","second"])
        finally:
            dispatcher.cancel()
            await asyncio.gather(dispatcher, return_exceptions=True)

    def test_single_instance(self):
        with instance_lock(self.root):
            with self.assertRaises(SystemExit), instance_lock(self.root):
                pass
        with instance_lock(self.root):
            pass

    @unittest.skipUnless(sys.platform == "win32","Windows only")
    def test_dpapi(self):
        from bot import secure
        path = self.root/"plugins/aihaoke.json"
        path.parent.mkdir()
        path.write_text('{"token":"fake-secret"}',"utf8")
        with patch.object(secure, "ROOT", self.root):
            secure.migrate()
            self.assertNotIn("fake-secret", path.read_text("utf8"))
            self.assertEqual(secure.transform(json.loads(path.read_text("utf8")), secure.unseal)["token"],"fake-secret")


if __name__ == "__main__":
    unittest.main()
