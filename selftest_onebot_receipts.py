"""Verify OneBot receipts and keep separate tests independent of a live NapCat."""
import asyncio
import json
import unittest

import aiohttp.web

from bot.client import OneBotClient
from bot.db import DB


class OneBotReceiptsTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.app = aiohttp.web.Application()
        self.app.router.add_get("/", self._websocket)
        self.connection = asyncio.Queue()
        self.actions = asyncio.Queue()
        self.runner = aiohttp.web.AppRunner(self.app)
        await self.runner.setup()
        site = aiohttp.web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        host, port = self.runner.addresses[0]
        self.client = OneBotClient(f"ws://{host}:{port}/")
        self.run_task = asyncio.create_task(self.client.run())
        self.ws = await asyncio.wait_for(self.connection.get(), 2)

    async def asyncTearDown(self):
        self.run_task.cancel()
        await asyncio.gather(self.run_task, return_exceptions=True)
        await self.runner.cleanup()

    async def _websocket(self, request):
        ws = aiohttp.web.WebSocketResponse()
        await ws.prepare(request)
        self.connection.put_nowait(ws)
        async for message in ws:
            self.actions.put_nowait(json.loads(message.data))
        return ws

    async def test_receipt_while_handling_message(self):
        handled = asyncio.Queue()

        async def on_event(event):
            if event.message_id == 10:
                ok = await self.client.send_private_confirmed(100, "课前[CQ:irrelevant]")
                handled.put_nowait(ok)
            handled.put_nowait(event.message_id)

        self.client.on_event = on_event
        for message_id in (10, 11):
            await self.ws.send_json({
                "post_type": "message", "message_type": "private", "message_id": message_id,
                "self_id": 200, "user_id": 100, "message": "#今日行程",
            })
        action = await asyncio.wait_for(self.actions.get(), 2)
        self.assertEqual(action["action"], "send_private_msg")
        self.assertEqual(action["params"]["message"], [
            {"type": "text", "data": {"text": "课前[CQ:irrelevant]"}},
        ])
        self.assertTrue(handled.empty())
        await self.ws.send_json({"status": "ok", "retcode": 0, "echo": action["echo"]})
        for expected in (True, 10, 11):
            self.assertEqual(await asyncio.wait_for(handled.get(), 2), expected)

    async def test_matches_out_of_order_and_cleans_up_on_disconnect(self):
        first = asyncio.create_task(self.client.call_action("first", {}))
        second = asyncio.create_task(self.client.call_action("second", {}))
        actions = {}
        for _ in range(2):
            action = await asyncio.wait_for(self.actions.get(), 2)
            actions[action["action"]] = action["echo"]
        await self.ws.send_json({"status": "failed", "retcode": 1200, "echo": actions["second"]})
        self.assertEqual((await asyncio.wait_for(second, 2))["retcode"], 1200)
        await self.ws.close()
        self.assertIsNone(await asyncio.wait_for(first, 2))
        self.assertFalse(self.client._pending)

    async def test_timeout_does_not_leak_request(self):
        self.assertIsNone(await self.client.call_action("missing", {}, timeout=0.05))
        self.assertFalse(self.client._pending)


class FeatureSettingsTest(unittest.TestCase):
    def test_owner_settings_and_pending_checklists(self):
        db = DB(":memory:")
        self.addCleanup(db._conn.close)
        self.assertIsNone(db.feature_value("agenda:1", "briefing"))
        db.set_feature_value("agenda:1", "briefing", "on 08:00")
        db.set_feature_value("agenda:1", "briefing", "off 09:00")
        self.assertEqual(db.feature_value("agenda:1", "briefing"), "off 09:00")
        self.assertIsNone(db.feature_value("agenda:2", "briefing"))
        undated = db.create_checklist(1, "无截止", ["一"])
        due = db.create_checklist(1, "有截止", ["一", "二"], deadline="2026-12-11")
        done = db.create_checklist(1, "已完成", ["一"])
        self.assertTrue(db.set_checklist_item(1, done, 1, True))
        db.create_checklist(2, "另一个人的清单", ["一"])
        self.assertEqual([row["id"] for row in db.list_pending_checklists(1, 10)], [due, undated])


if __name__ == "__main__":
    unittest.main()
