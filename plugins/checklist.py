"""在 QQ 私聊里创建、查看和勾选个人清单。"""

import logging
import sqlite3
from datetime import datetime

from bot import events
from bot.router import Plugin
from plugins.checklist_language import creation_intent, parse_checklist
from plugins.deadlines import SHANGHAI

log = logging.getLogger("checklist")
PAGE_SIZE = 10
MAX_TITLE = 48
MAX_ITEMS = 20
MAX_ITEM_LENGTH = 100
MAX_NOTE = 240
SQLITE_MAX_INTEGER = (1 << 63) - 1
CREATE_EXAMPLE = "#清单 创建 期末复习 | 看讲义 | 做习题"
NATURAL_EXAMPLE = "帮我建个期末复习清单，明晚8点前完成，要看讲义、做习题，备注把错题拍照。"
USAGE = (
    f"创建　{CREATE_EXAMPLE}\n"
    "列表　#清单\n"
    "详情　#清单 <编号>\n"
    "勾选　#清单 勾选 <清单编号> <条目号>\n"
    "恢复　#清单 取消勾选 <清单编号> <条目号>"
)


def _positive_int(value: str) -> int | None:
    if not value.isascii() or not value.isdecimal() or len(value) > 19:
        return None
    number = int(value)
    return number if 1 <= number <= SQLITE_MAX_INTEGER else None


class ChecklistPlugin(Plugin):
    redact_prefixes = ("#清单",)
    COMMANDS = (
        ("#清单", "[编号]", False, "私聊查看自己的清单或指定清单"),
        ("#清单 创建", "<标题> | <条目1> | <条目2>", False, "创建带条目的个人清单"),
        ("#清单 列表", "[页码]", False, "查看个人清单列表的指定页"),
        ("#清单 勾选", "<清单编号> <条目号>", False, "标记条目完成"),
        ("#清单 取消勾选", "<清单编号> <条目号>", False, "恢复条目为待办"),
    )

    def log_redaction(self, text: str) -> str | None:
        return "创建个人清单 <正文已隐去>" if creation_intent(text) else None

    async def on_message(self, ev: events.MessageEvent) -> bool:
        text = events.text_of(ev.segments).strip()
        parts = text.split(maxsplit=2)
        command_request = bool(parts and parts[0] == "#清单")
        natural_request = ev.message_type == "private" and creation_intent(text)
        if not command_request and not natural_request:
            return False
        if not ev.user_id:
            return True
        if ev.message_type != "private":
            await self.router.reply(ev, "请私聊机器人使用个人清单。")
            return True

        command = parts[1] if len(parts) > 1 else "列表"
        arg = parts[2] if len(parts) == 3 else ""
        try:
            if natural_request:
                draft = parse_checklist(text, datetime.now(SHANGHAI))
                if not draft.items:
                    reply = f"你想在清单里放哪些事项？可以直接发「{NATURAL_EXAMPLE}」"
                else:
                    reply = self._save(ev.user_id, draft.title or "待办清单", draft.items,
                                       deadline=draft.deadline, note=draft.note)
            else:
                reply = self._handle_command(ev.user_id, command, arg)
        except ValueError as exc:
            reply = f"{exc}\n请把调整后的清单再发一次。"
        except sqlite3.Error:
            log.exception("个人清单操作失败")
            reply = "清单暂时无法保存或读取，请稍后重试。"
        await self.router.reply(ev, self.router.build_message(reply))
        return True

    def _handle_command(self, owner: int, command: str, arg: str) -> str:
        if command == "创建":
            return self._create(owner, arg)
        if command == "列表":
            page = _positive_int(arg) if arg else 1
            if page is None or (page - 1) * PAGE_SIZE > SQLITE_MAX_INTEGER:
                return "请填写有效页码，例如「#清单 列表 2」。"
            return self._list(owner, page)
        if command in ("勾选", "取消勾选"):
            return self._mark(owner, command, arg)
        checklist_id = _positive_int(arg if command == "查看" else command)
        if checklist_id is not None and (command == "查看" or not arg):
            return self._show(owner, checklist_id)
        return USAGE

    def _create(self, owner: int, arg: str) -> str:
        raw = arg.replace("｜", "|")
        parts = raw.split("|") if "|" in raw else raw.splitlines()
        parts = [" ".join(part.split()) for part in parts]
        if len(parts) < 2 or not all(parts):
            return f"请填写标题和至少一个条目。\n示例　{CREATE_EXAMPLE}"
        title, *items = parts
        return self._save(owner, title, items)

    def _save(self, owner: int, title: str, items: list[str], *,
              deadline: str | None = None, note: str = "") -> str:
        if len(title) > MAX_TITLE:
            return f"标题最多 {MAX_TITLE} 个字符。"
        if len(items) > MAX_ITEMS or any(len(item) > MAX_ITEM_LENGTH for item in items):
            return f"每份清单最多 {MAX_ITEMS} 项，每项最多 {MAX_ITEM_LENGTH} 个字符。"
        if len(note) > MAX_NOTE:
            return f"备注最多 {MAX_NOTE} 个字符。"
        checklist_id = self.db.create_checklist(owner, title, items, deadline=deadline, note=note)
        return f"已创建个人清单。\n{self._show(owner, checklist_id)}"

    def _list(self, owner: int, page: int) -> str:
        rows = self.db.list_checklists(owner, PAGE_SIZE + 1, (page - 1) * PAGE_SIZE)
        if not rows:
            return (f"还没有个人清单。\n{NATURAL_EXAMPLE}" if page == 1
                    else "这一页没有清单。发「#清单」返回第一页。")
        lines = [f"☑️ 我的清单 · 第 {page} 页"]
        for row in rows[:PAGE_SIZE]:
            deadline = f"　截止 {row['deadline']}" if row["deadline"] else ""
            lines.append(f"#{row['id']}　{row['title']}　{row['completed']}/{row['total']} 项已完成{deadline}")
        lines.append(f"发「#清单 {rows[0]['id']}」查看详情。")
        if len(rows) > PAGE_SIZE:
            lines.append(f"下一页　#清单 列表 {page + 1}")
        return "\n".join(lines)

    def _show(self, owner: int, checklist_id: int) -> str:
        data = self.db.get_checklist(owner, checklist_id)
        if data is None:
            return "没有找到这份清单。发「#清单」查看自己的清单。"
        items = data["items"]
        completed = sum(item["done"] for item in items)
        lines = [f"☑️ #{checklist_id}　{data['title']} · {completed}/{len(items)} 完成"]
        if data["deadline"]:
            lines.append(f"截止　{data['deadline']}")
        if data["note"]:
            lines.append(f"备注　{data['note']}")
        lines.extend(
            f"{'✅' if item['done'] else '⬜'} {item['position']}. {item['text']}"
            for item in items
        )
        pending = next((item["position"] for item in items if not item["done"]), None)
        if pending is not None:
            lines.append(f"勾选第 {pending} 项　#清单 勾选 {checklist_id} {pending}")
        return "\n".join(lines)

    def _mark(self, owner: int, command: str, arg: str) -> str:
        ids = arg.split()
        if len(ids) != 2:
            return f"请填写清单编号和条目号，例如「#清单 {command} 1 2」。"
        checklist_id, position = map(_positive_int, ids)
        if checklist_id is None or position is None:
            return "清单编号和条目号必须是正整数。"
        done = command == "勾选"
        if not self.db.set_checklist_item(owner, checklist_id, position, done):
            return "没有找到这份清单或这个条目。发「#清单」查看自己的清单。"
        status = "标记完成" if done else "恢复为待办"
        return f"清单 #{checklist_id} 的第 {position} 项已{status}。"
