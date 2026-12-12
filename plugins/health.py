"""Read-only owner summary, without chat text, URLs, or credentials."""
import json
import time
from pathlib import Path

from bot import events
from bot.router import Plugin
from plugins.sjtu_education import timetable_status, LessonsError

SOURCES = {"canvas": "Canvas", "aihaoke": "知途好课", "sjtu_academic": "第二课堂",
           "jwc": "教务处", "sjtu_notice": "学校官网", "bilibili": "B 站"}


def health_lines():
    for module, label in SOURCES.items():
        path = Path(__file__).with_name(f".{module}_state.json")
        try:
            data = json.loads(path.read_text(encoding="utf8"))
            stamp = float(data.get("last_ok") or 0)
            error = str(data.get("last_error") or "")
            age = int((time.time() - stamp) / 60)
            if error:
                state = "需更新授权" if "auth" in error or "401" in error else "最近同步失败"
            elif data.get("partial") or data.get("errors"):
                state = "部分同步"
            elif not stamp:
                state = "未同步"
            elif age >= (1500 if module == "bilibili" else 45):
                state = "数据可能过期"
            else:
                state = "近期同步成功"
            if stamp:
                state += f"（{age} 分钟前成功）"
        except FileNotFoundError:
            state = "无同步记录"
        except (OSError, ValueError, TypeError, AttributeError, OverflowError):
            state = "状态文件异常"
        yield f"{label}  {state}"


class HealthPlugin(Plugin):
    COMMANDS = (("#系统状态", "", True, "私聊查看连接、投递与校园数据状态"),)

    def setup(self, router):
        super().setup(router)
        self.started = time.monotonic()

    async def on_message(self, ev):
        if events.text_of(ev.segments).strip() != "#系统状态":
            return False
        if not self.router.is_owner(ev.user_id):
            return True
        if ev.message_type != "private":
            await self.router.reply(ev, "请私聊机器人查询系统状态。")
            return True
        active, recent = self.db.delivery_stats()
        ws = self.client.ws
        pending = sum(n for k, n in active.items() if k not in ("expired", "confirmed", "cancelled"))
        lines = [f"QQBot 运行 {int((time.monotonic()-self.started)/60)} 分钟",
                 "连接正常" if ws and not ws.closed else "连接已断开",
                 f"当前排队事件 {self.client.backlog}，累计拒绝 {self.client.dropped}",
                 f"提醒待重试或发送中 {pending}，累计过期 {active.get('expired',0)}",
                 "最近 24 小时主动私聊投递",
                 f"确认 {recent.get('confirmed',0)}，失败 {recent.get('failed',0)}，"
                 f"断线 {recent.get('offline',0)}，未知 {recent.get('unknown',0)}", *health_lines()]
        try:
            lines.extend(timetable_status())
        except (LessonsError, OSError, ValueError):
            lines.append("课表文件异常，请重新同步。")
        await self.router.reply(ev, self.router.build_message("\n".join(lines)))
        return True
