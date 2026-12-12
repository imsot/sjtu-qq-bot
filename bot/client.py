"""OneBot v11 WebSocket 客户端：连接、收发、自动重连"""
import asyncio
import json
import logging
from uuid import uuid4

import aiohttp

from . import events

log = logging.getLogger("client")


class OneBotClient:
    def __init__(self, ws_url: str):
        self.ws_url = ws_url
        self.session: aiohttp.ClientSession | None = None
        self.ws = None
        self.on_event = None  # async 回调，收到事件时调用（由 Router 提供）
        self._send_lock = asyncio.Lock()
        self.db = None
        self._events = asyncio.Queue(maxsize=512)
        self._workers = set()
        self._sessions = {}
        self._slots = asyncio.Semaphore(16)
        self.dropped = 0
        self._pending: dict[str, asyncio.Future] = {}
        self._self_id = 0

    @property
    def self_id(self) -> int:
        return self._self_id

    @property
    def backlog(self):
        return self._events.qsize() + len(self._workers)

    async def run(self):
        """主循环：连接 -> 读取事件 -> 断线重连（永久运行）"""
        dispatcher = asyncio.create_task(self._dispatch_events())
        try:
            while True:
                try:
                    await self._run_once()
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    log.warning("连接异常: %s", e)
                finally:
                    if self.session is not None:
                        try:
                            await self.session.close()
                        except Exception:
                            pass
                        self.session = None
                log.info("5 秒后尝试重连 %s ...", self.ws_url)
                await asyncio.sleep(5)
        finally:
            dispatcher.cancel()
            await asyncio.gather(dispatcher, return_exceptions=True)
            for worker in self._workers:
                worker.cancel()
            await asyncio.gather(*self._workers, return_exceptions=True)

    async def _run_once(self):
        self.session = aiohttp.ClientSession()
        log.info("正在连接 %s ...", self.ws_url)
        async with self.session.ws_connect(self.ws_url, heartbeat=30) as ws:
            self.ws = ws
            log.info("WS 已连接 ✅")
            try:
                async for msg in ws:
                    if msg.type == aiohttp.WSMsgType.TEXT:
                        self._handle_text(msg.data)
                    elif msg.type in (
                        aiohttp.WSMsgType.CLOSED,
                        aiohttp.WSMsgType.CLOSE,
                        aiohttp.WSMsgType.ERROR,
                    ):
                        log.info("WS 连接被关闭")
                        break
            finally:
                self.ws = None
                self._disconnect_requests()

    def _disconnect_requests(self):
        for response in self._pending.values():
            if not response.done():
                response.set_result(None)

    def _handle_text(self, data: str):
        try:
            obj = json.loads(data)
        except (ValueError, TypeError):
            return
        if not isinstance(obj, dict):
            return
        if obj.get("post_type") is None:
            echo = obj.get("echo")
            response = self._pending.get(echo) if isinstance(echo, str) else None
            if response is not None and not response.done():
                response.set_result(obj)
            return
        if obj.get("self_id"):
            self._self_id = int(obj["self_id"])
        ev = events.parse_event(obj)
        if ev is not None:
            try:
                self._events.put_nowait(ev)
            except asyncio.QueueFull:
                self.dropped += 1
                log.error("事件队列已满，累计拒绝 %s", self.dropped)

    async def _dispatch_events(self):
        # Keep a FIFO chain per conversation without blocking the receipt reader.
        while True:
            ev = await self._events.get()
            if len(self._workers) >= 256:
                await asyncio.wait(self._workers, return_when=asyncio.FIRST_COMPLETED)
            group = getattr(ev, "group_id", None)
            key = ("group", group) if group else ("private", getattr(ev, "user_id", None))
            worker = asyncio.create_task(self._handle_event(ev, key, self._sessions.get(key)))
            self._sessions[key] = worker
            self._workers.add(worker)
            worker.add_done_callback(self._workers.discard)

    async def _handle_event(self, ev, key, previous):
        try:
            if previous:
                await previous
            async with self._slots:
                if self.on_event:
                    await self.on_event(ev)
        except Exception:
            log.exception("处理事件失败")
        finally:
            if self._sessions.get(key) is asyncio.current_task():
                self._sessions.pop(key, None)

    async def send_action(self, action: str, params: dict) -> bool:
        """发送一个 OneBot action（如 send_group_msg / set_group_ban）。发完即返回。"""
        return await self._write_action(self.ws, {"action": action, "params": params})

    async def call_action(self, action: str, params: dict, *, timeout: float = 15) -> dict | None:
        """等待对应的 OneBot 回执。断线或超时可返回 None。"""
        ws = self.ws
        if ws is None:
            return None
        loop = asyncio.get_running_loop()
        echo = uuid4().hex
        response = loop.create_future()
        self._pending[echo] = response
        payload = {"action": action, "params": params, "echo": echo}
        expires = loop.time() + timeout
        try:
            if not await asyncio.wait_for(self._write_action(ws, payload), timeout):
                return None
            if response.done():
                return response.result()
            return await asyncio.wait_for(response, max(0, expires - loop.time()))
        except asyncio.TimeoutError:
            log.warning("等待 %s 回执超时", action)
            return None
        finally:
            self._pending.pop(echo, None)
            if not response.done():
                response.cancel()

    async def send_private_confirmed(self, user_id: int, message) -> bool:
        # 文本消息段保留原样，避免课程名/待办内容被解释为 CQ 代码。
        if isinstance(message, str):
            message = [{"type": "text", "data": {"text": message}}]
        return await self._confirmed(user_id, message)

    async def deliver(self, user_id, message, *, key, source, expires):
        decision = self.db.claim_delivery(key, source, expires)
        if decision != "send":
            return decision == "confirmed"
        if isinstance(message, str):
            message = [{"type": "text", "data": {"text": message}}]
        return await self._confirmed(user_id, message, source, key)

    async def _confirmed(self, user_id, message, source="通知", key=None):
        status = "offline"
        if self.ws is not None:
            response = await self.call_action("send_private_msg", {"user_id": user_id, "message": message})
            status = "unknown" if response is None else "confirmed" if response.get("retcode") == 0 else "failed"
        if self.db is not None:
            self.db.record_delivery(source, status, key)
        return status == "confirmed"

    async def _write_action(self, ws, payload: dict) -> bool:
        action = payload["action"]
        if ws is None:
            log.warning("WS 未连接，无法发送 %s", action)
            return False
        try:
            async with self._send_lock:
                if self.ws is not ws:
                    return False
                await ws.send_json(payload)
            return True
        except Exception as e:
            log.warning("发送 %s 失败: %s", action, e)
            return False
