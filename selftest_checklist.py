"""离线验证清单创建、查看、持久化和用户隔离。"""

import asyncio
import sqlite3
import tempfile
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from bot import events
from bot.db import DB
from bot.router import Router
from plugins.checklist import ChecklistPlugin
from plugins.checklist_language import creation_intent, parse_checklist
from plugins.deadlines import SHANGHAI
from plugins.help import HelpPlugin


class FakeClient:
    def __init__(self):
        self.last_message = None

    async def send_action(self, action, params):
        self.last_message = events.text_of(events.parse_segments(params["message"]))
        return True


def build_old_database(path: str):
    with sqlite3.connect(path) as conn:
        conn.execute(
            """CREATE TABLE reminders(
                id INTEGER PRIMARY KEY, target TEXT NOT NULL, fire_at REAL NOT NULL,
                content TEXT NOT NULL, owner TEXT NOT NULL)"""
        )
        conn.execute(
            "INSERT INTO reminders VALUES (1, 'private:101', 600, '已有提醒', '101')"
        )
    conn.close()


def check_language():
    now = datetime(2026, 12, 4, 13, 30, tzinfo=SHANGHAI)
    draft = parse_checklist("帮我建个期末复习清单，明晚8点前完成，要看讲义、做习题，备注把错题拍照。", now)
    assert (draft.title, draft.items, draft.deadline, draft.note) == (
        "期末复习", ["看讲义", "做习题"], "2026-12-05 20:00", "把错题拍照",
    )
    draft = parse_checklist("把买菜和倒垃圾列成清单，下周三18:30截止，备注是用优惠券，记得看有效期", now)
    assert draft.items == ["买菜", "倒垃圾"] and draft.deadline == "2026-12-09 18:30"
    assert draft.note == "用优惠券，记得看有效期"
    draft = parse_checklist("给我创建一个清单叫课题汇报，先写稿再检查，截止日期为12月10日。", now)
    assert draft.title == "课题汇报" and draft.items == ["写稿", "检查"] and draft.deadline == "2026-12-10"
    draft = parse_checklist("麻烦帮我建个清单，三小时后完成，事项是收衣服、整理桌面", now)
    assert draft.deadline == "2026-12-04 16:30" and draft.items == ["收衣服", "整理桌面"]
    draft = parse_checklist("帮我建个清单，明晚九点前提交报告，备注提前检查", now)
    assert draft.items == ["提交报告"] and draft.deadline == "2026-12-05 21:00"
    draft = parse_checklist("帮我建个清单，今天晚上12点前备份文档", now)
    assert draft.items == ["备份文档"] and draft.deadline == "2026-12-05 00:00"
    draft = parse_checklist("帮我建个清单，明晚去散步，备注下周五之前考虑换一条路线", now)
    assert draft.items == ["明晚去散步"] and draft.deadline is None and "下周五" in draft.note
    for text in ("怎么建个清单", "帮我整理一下已有清单", "建清单，有什么好处？", "不要建个清单"):
        assert not creation_intent(text), text
    for text in ("明晚25点前完成", "截止2月30日", "截止有空的时候", "截止明晚", "明天截止，下周一截止"):
        try:
            parse_checklist(f"帮我建个清单，买菜，{text}", now)
        except ValueError:
            pass
        else:
            raise AssertionError(f"不明确的截止时间被接受：{text}")
    return now


def check_old_checklists(path: str):
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE checklists(id INTEGER PRIMARY KEY, owner INTEGER NOT NULL, title TEXT NOT NULL)")
        conn.execute(
            """CREATE TABLE checklist_items(
                checklist_id INTEGER NOT NULL REFERENCES checklists(id), position INTEGER NOT NULL,
                text TEXT NOT NULL, done INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(checklist_id, position))"""
        )
        conn.execute("INSERT INTO checklists VALUES (7, 101, '原来的清单')")
        conn.execute("INSERT INTO checklist_items VALUES (7, 1, '原来的条目', 1)")
    conn.close()
    db = DB(path)
    assert db.get_checklist(101, 7) == {
        "title": "原来的清单", "deadline": None, "note": "",
        "items": [{"title": "原来的清单", "deadline": None, "note": "",
                   "position": 1, "text": "原来的条目", "done": 1}],
    }
    assert db.get_checklist(102, 7) is None
    db._conn.close()


async def main():
    now = check_language()
    with tempfile.TemporaryDirectory() as folder:
        check_old_checklists(str(Path(folder) / "legacy-checklists.db"))
        db_path = str(Path(folder) / "bot.db")
        build_old_database(db_path)
        db = DB(db_path)
        assert db.list_reminders("101")[0]["content"] == "已有提醒"
        client = FakeClient()
        router = Router(client, db, SimpleNamespace(OWNER_QQ=100, KEYWORDS={}))
        checklist = ChecklistPlugin()
        router.register(checklist)
        router.register(HelpPlugin())

        async def say(text: str, user: int = 101, *, group: bool = False):
            client.last_message = None
            msg = events.MessageEvent(
                "group" if group else "private", user, 900 if group else None, 1,
                [events.Segment("text", {"text": text})], text, 999,
            )
            await router.handle(msg)
            return client.last_message

        assert "还没有" in await say("#清单")
        assert "#清单 创建" in await say("#指令")
        assert "至少一个条目" in await say("#清单 创建 标题 ||")
        assert "标题最多" in await say("#清单 创建 " + "字" * 49 + " | 条目")
        assert "每份清单最多" in await say("#清单 创建 标题 | " + "字" * 101)
        assert "请私聊" in await say("#清单 创建 群内清单 | 这是群消息", group=True)

        created = await say("  #清单 创建 期末复习 ｜ 看讲义 ｜ 做习题  ")
        assert "已创建" in created and "⬜ 1. 看讲义" in created and "0/2 完成" in created
        assert "#1" in await say("#清单 列表 1   ")
        assert "看讲义" in await say("#清单 查看 1")
        assert "已标记完成" in await say("#清单 勾选 1 2")
        assert "已标记完成" in await say("#清单 勾选 1 2")
        assert "✅ 2. 做习题" in await say("#清单 1")
        assert "已恢复为待办" in await say("#清单 取消勾选 1 2")
        assert "⬜ 2. 做习题" in await say("#清单 1")
        assert "没有找到" in await say("#清单 勾选 1 3")
        assert "正整数" in await say("#清单 勾选 9223372036854775808 2")
        assert "有效页码" in await say("#清单 列表 9223372036854775807")
        assert "已标记完成" in await say("#清单 勾选 1 1")

        second = await say("#清单 创建 旅行\n带证件\n装行李", user=102)
        assert "带证件" in second
        assert "期末复习" not in await say("#清单", user=102)
        assert "旅行" not in await say("#清单", user=101)
        assert "没有找到" in await say("#清单 1", user=102)
        assert "没有找到" in await say("#清单 取消勾选 1 1", user=102)
        assert "请私聊" in await say("#清单 1", group=True)
        assert "✅ 1. 看讲义" in await say("#清单 1")
        assert router._log_text(" #清单 创建 私人事项 | 私人条目") == "#清单 <正文已隐去>"

        # 条目插入失败时，标题和此前写入的条目也应回滚。
        try:
            db.create_checklist(101, "回滚测试", ["第一项", None])
        except sqlite3.IntegrityError:
            pass
        else:
            raise AssertionError("非法条目被保存")
        assert all(row["title"] != "回滚测试" for row in db.list_checklists(101, 20, 0))

        for idx in range(10):
            db.create_checklist(101, f"清单 {idx}", ["条目"])
        assert "下一页" in await say("#清单")
        assert "期末复习" in await say("#清单 列表 2")
        db._conn.close()

        reopened = DB(db_path)
        router.db = checklist.db = reopened
        assert "✅ 1. 看讲义" in await say("#清单 1")
        assert "旅行" in await say("#清单", user=102)
        assert reopened.list_reminders("101")[0]["content"] == "已有提醒"

        natural = "帮我建个期末复习清单，明晚8点前完成，要看视频、做模拟卷，备注是找同学互改。"
        with patch("plugins.checklist.datetime") as clock:
            clock.now.return_value = now
            assert await say(natural, group=True) is None
            reply = await say(natural)
            assert "截止　2026-12-05 20:00" in reply and "备注　找同学互改" in reply
            assert "看视频" in reply and "做模拟卷" in reply
            assert router._log_text(natural) == "创建个人清单 <正文已隐去>"
            count = len(reopened.list_checklists(101, 50, 0))
            assert "具体一些" in await say("帮我建个清单，做习题，截止时间待定")
            assert len(reopened.list_checklists(101, 50, 0)) == count
        saved_id = reopened.list_checklists(101, 1, 0)[0]["id"]
        assert "没有找到" in await say(f"#清单 {saved_id}", user=102)
        reopened._conn.close()

    print("PASS: natural language, deadline and note, migration, ownership, and checklist regression")


if __name__ == "__main__":
    asyncio.run(main())
