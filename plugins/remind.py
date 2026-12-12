"""定时提醒：SQLite 持久化 + 后台轮询（仅主人可用）"""
import asyncio
import logging
import re
import time
from datetime import datetime, timedelta

from bot import events
from bot.router import Plugin
from plugins.agenda import agenda_briefing_time
from plugins.checklist_language import _calendar_day, _clock_time
from plugins.deadlines import SHANGHAI

# 相对时间：'5分钟' / '2小时' / '3天后'
REL_RE = re.compile(r"^(\d+)\s*(分钟|小时|天)(后)?")


def parse_remind(text: str) -> tuple[float | None, str | None]:
    now = datetime.now(SHANGHAI)
    try:
        if m := REL_RE.match(text):
            unit = {"分钟": 60, "小时": 3600, "天": 86400}[m[2]]
            fire = now + timedelta(seconds=int(m[1]) * unit)
            rest = text[m.end():]
        else:
            day, rest, part = _calendar_day(text, now) or (now.date(), text, "")
            clock, rest, shift = _clock_time(rest.strip(), part)
            if clock is None:
                return None, None
            fire = datetime.combine(day, clock, SHANGHAI) + timedelta(days=shift)
            if fire <= now:
                fire += timedelta(days=1)
            if fire <= now:
                return None, None
        return fire.timestamp(), rest.strip() or "到点啦"
    except (ValueError, OverflowError, OSError):
        return None, None


def fmt_time(ts: float) -> str:
    return datetime.fromtimestamp(ts, SHANGHAI).strftime("%m-%d %H:%M")


class RemindPlugin(Plugin):
    COMMANDS = (
        ("#提醒", "<时间> <内容>", True, "设置定时提醒,如 #提醒 5分钟 喝水"),
        ("#我的提醒", "", True, "查看待办提醒"),
        ("#取消提醒", "<编号>", True, "取消某条提醒"),
    )

    def setup(self, router):
        super().setup(router)
        self._tick_task = asyncio.create_task(self._tick())
        self._greet_task = asyncio.create_task(self._greet_loop())
        self._greeted_date = None

    async def _tick(self):
        while True:
            try:
                await self._fire_due()
            except asyncio.CancelledError:
                raise
            except Exception:
                logging.exception("检查提醒失败")
            await asyncio.sleep(20)

    # ---------- 每日早安问候 ----------
    async def _greet_loop(self):
        """每天 MORNING_GREET_TIME 私聊问候主人"""
        while True:
            try:
                target = self.cfg.MORNING_GREET_TIME.strip()
                now = datetime.now()
                if target and now.strftime("%H:%M") == target and self._greeted_date != now.date():
                    await self._send_morning_greeting()
                    self._greeted_date = now.date()
            except asyncio.CancelledError:
                raise
            except Exception:
                pass  # 单次失败不致命
            await asyncio.sleep(30)  # 每 30 秒检查一次，保证不跳过到点的那分钟

    async def _send_morning_greeting(self):
        owner = self.cfg.OWNER_QQ
        if not owner:
            return
        has_agenda = agenda_briefing_time(self.db, owner) is not None
        if not has_agenda:
            message = await self._build_greeting()
            await self.client.send_private_confirmed(owner, message)
        # 给其他指定用户的问候（通用版，不带称呼）
        for qq in self.cfg.MORNING_GREET_TARGETS:
            if qq == owner and has_agenda:
                continue
            message = await self._build_greeting(is_owner=False)
            await self.client.send_private_confirmed(qq, message)

    async def _build_greeting(self, is_owner: bool = True) -> str:
        """用 AI 按人设生成早安问候；AI 不可用时用默认文案"""
        try:
            chat = next(
                (p for p in self.router.plugins if type(p).__name__ == "ChatPlugin"), None
            )
            if chat is not None and chat._ai is not None:
                if is_owner:
                    prompt = "现在是早上九点，请用你的人设对主人说一句早安问候，一句到两句话即可，不要解释。"
                else:
                    prompt = "现在是早上九点，请用你的人设说一句早安问候，一句到两句话即可，不要加称呼，不要解释。"
                reply = await chat._ask(chat.cfg.CHAT_PERSONA, [{"role": "user", "content": prompt}])
                if reply:
                    return reply
        except Exception:
            pass  # AI 失败走默认文案
        if is_owner:
            return f"早上好呀，{self.cfg.BOT_NAME}来问安啦～今天也要元气满满！☀️"
        return f"早安～新的一天也要元气满满哦！☀️"

    async def _fire_due(self):
        for r in self.db.due_reminders(time.time()):
            msg = f"⏰ 主人，到点了！\n{r['content']}"
            key = f"reminder:{r['id']}"
            expires = r["fire_at"] + getattr(self.cfg, "REMINDER_TTL", 86400)
            if not self.db.reminder_pending(r["id"]):
                continue
            confirmed = await self.client.deliver(int(r["owner"]), msg, key=key, source="提醒", expires=expires)
            if confirmed or self.db.delivery_expired(key):
                self.db.delete_reminder(r["id"])

    async def on_message(self, ev: events.MessageEvent) -> bool:
        text = events.text_of(ev.segments).strip()
        if not text.startswith("#"):
            return False
        if not self.router.is_owner(ev.user_id):
            return False
        cmd, _, arg = text.partition(" ")
        if cmd in ("#提醒", "#我的提醒", "#取消提醒") and ev.message_type != "private":
            await self.router.reply(ev, "请私聊机器人管理个人提醒。")
            return True
        cmd = cmd.strip()
        arg = arg.strip()

        if cmd == "#提醒":
            if not arg:
                await self.router.reply(ev, "用法：`#提醒 5分钟 喝水` 或 `#提醒 明早8点 打卡`")
                return True
            fire_at, content = parse_remind(arg)
            if fire_at is None:
                await self.router.reply(
                    ev, "时间格式没看懂哦～试试 `#提醒 5分钟 喝水` 或 `#提醒 明早8点 打卡`"
                )
                return True
            rid = self.db.add_reminder(
                target=f"private:{ev.user_id}", fire_at=fire_at, content=content, owner=str(ev.user_id)
            )
            await self.router.reply(ev, f"好嘞！已记下 #{rid}：{fmt_time(fire_at)} {content}，到点提醒你～")
            return True

        if cmd == "#我的提醒":
            rows = self.db.list_reminders(str(ev.user_id))
            if not rows:
                await self.router.reply(ev, "现在还没有待提醒的事项哦～")
            else:
                lines = [f"#{r['id']} {fmt_time(r['fire_at'])}：{r['content']}" for r in rows]
                await self.router.reply(ev, "你的待办提醒：\n" + "\n".join(lines))
            return True

        if cmd == "#取消提醒":
            if not arg.isdigit():
                await self.router.reply(ev, "用法：`#取消提醒 <编号>`（编号见 `#我的提醒`）")
                return True
            rid = int(arg)
            if any(r["id"] == rid for r in self.db.list_reminders(str(ev.user_id))):
                self.db.cancel_delivery(f"reminder:{rid}")
                self.db.delete_reminder(rid)
                await self.router.reply(ev, f"已取消提醒 #{rid} ✅")
            else:
                await self.router.reply(ev, f"没找到 #{rid} 哦～")
            return True

        return False
