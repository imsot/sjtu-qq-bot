"""离线验证官网公告解析、持久化、重复检查和断线补发。"""

import argparse
import asyncio
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from bot import events
from bot.db import DB
from bot.router import Router
from plugins import sjtu_notice
from plugins.notice_guidance import article_paragraphs, guidance_lines


class FakeClient:
    def __init__(self):
        self.ws = SimpleNamespace(closed=False)
        self.sent = []
        self.accept = True

    async def send_private_confirmed(self, owner, text):
        return self.ws is not None and await self.send_action("send_private_msg", {"user_id": owner, "message": text})

    async def send_action(self, action, params):
        if not self.accept:
            return False
        self.sent.append((action, params))
        return True


def fixture(number: int, title: str) -> str:
    return (f'<li><a title="标题提示" href="/tg/20261204/{number}.html?ref=menu">'
            f'&nbsp;<b>{title}</b></a><span class="time">2026.12.03</span></li>')


async def main(pages: list[Path], articles: list[Path]):
    old = fixture(90001, "已经发布")
    new = fixture(90002, "奖学金 &amp; 交流")
    external = '<li><a href="https://example.invalid/tg/20261204/90003.html">其他网站</a></li>'
    notices = sjtu_notice._parse_notices(old + new + new + external)
    assert list(notices) == ["90001", "90002"]
    assert notices["90002"]["published"] == "2026-12-03"
    assert notices["90002"]["title"] == "奖学金 & 交流"
    assert notices["90002"]["url"].endswith("/90002.html")
    for page in pages:
        entries = sjtu_notice._parse_notices(page.read_text(encoding="utf-8"))
        assert entries, page
        print(f"官网样本 {page.name}：{len(entries)} 条")

    for path in articles:
        parsed = article_paragraphs(path.read_text(encoding="utf-8"))
        guide = guidance_lines("示例公告", parsed, {"申报": "申报"})
        assert parsed and any(line.startswith("正文依据") for line in guide), path
        assert any(line.startswith("时间要求") and "月" in line for line in guide), path
        print(f"官网正文 {path.name}：已核验匹配依据和时间要求")

    body = article_paragraphs("""
        <header>无关导航标签</header><div class="Article_content ">
        <p>本次支持 <b>AI</b> 方向。评选对象：全日制在校学生。</p>
        <script>隐藏词语</script><p>报名截止日期为 2026年12月15日。</p>
        <p>请扫描二维码并提交申请材料。</p>
        </div><footer>无关页脚标签</footer>
    """)
    guide = "\n".join(guidance_lines("竞赛报名", body, {"ai": "AI"}))
    assert "关注命中：AI" in guide and "正文依据" in guide
    assert "时间要求" in guide and "12月15日" in guide
    assert "先核对资格" in guide and "全日制在校学生" in guide
    assert "办理线索" in guide and "二维码" in guide
    assert not guidance_lines("Chair 安排", body, {"无关导航标签": "无关导航标签", "隐藏词语": "隐藏词语"})
    assert not guidance_lines("Chair 安排", [], {"ai": "AI"})
    assert "正文暂未读取" in "\n".join(guidance_lines("AI 报名", [], {"ai": "AI"}))
    history = ["截至2026年11月30日已收到一批申请。"]
    assert "时间要求" not in "\n".join(guidance_lines("AI 报名", history, {"ai": "AI"}))

    with tempfile.TemporaryDirectory() as folder, patch.object(
        sjtu_notice, "STATE_PATH", Path(folder) / "notice-state.json"
    ):
        client = FakeClient()
        db_path = str(Path(folder) / "bot.db")
        db = DB(db_path)
        router = Router(client, db, SimpleNamespace(OWNER_QQ=42))
        plugin = sjtu_notice.SjtuNoticePlugin()
        router.register(plugin)
        plugin._task.cancel()

        plugin._fetch = AsyncMock(return_value=({"90001": notices["90001"]}, None, True))
        assert "首次同步" in await plugin.check_once()
        assert not client.sent and sjtu_notice._read_state()["seen"] == ["90001"]

        client.accept = False
        plugin._fetch.return_value = (notices, None, True)
        assert "待推送 1 条" in await plugin.check_once()
        assert len(sjtu_notice._read_state()["pending"]) == 1

        # 模拟进程重启：新实例从状态文件读取待发队列。
        resumed = sjtu_notice.SjtuNoticePlugin()
        resumed.setup(router)
        resumed._task.cancel()
        resumed._fetch = AsyncMock(side_effect=TimeoutError())
        client.accept = True
        assert "已提交推送 1 条" in await resumed.check_once()
        action, params = client.sent[-1]
        assert action == "send_private_msg" and params["user_id"] == 42
        assert "奖学金 & 交流" in params["message"][0]["data"]["text"]
        assert not sjtu_notice._read_state()["pending"]
        resumed._fetch.side_effect = None
        resumed._fetch.return_value = (notices, None, True)
        assert "新增 0 条" in await resumed.check_once()
        assert len(client.sent) == 1

        status = events.MessageEvent("private", 42, None, 1,
                                     [events.Segment("text", {"text": "#官网状态"})],
                                     "#官网状态", 1)
        await router.handle(status)
        assert "累计记录：2 条" in client.sent[-1][1]["message"]
        status.user_id = 43
        client.sent.clear()
        await router.handle(status)
        assert not client.sent
        status.user_id = 42
        status.segments = [events.Segment("text", {"text": "#官网检查"})]
        with patch.object(plugin, "check_once", AsyncMock(return_value="新增 0 条")) as check:
            await router.handle(status)
            assert "新增 0 条" in client.sent[-1][1]["message"]
            await router.handle(status)
            assert "间隔一分钟" in client.sent[-1][1]["message"]
            check.assert_awaited_once()

        recovered = sjtu_notice.SjtuNoticePlugin()
        recovered._fetch_page = AsyncMock(side_effect=[
            {"90002": notices["90002"]}, {"90001": notices["90001"]},
        ])
        found, error, complete = await recovered._fetch({"90001"})
        assert found == notices and error is None and complete
        assert recovered._fetch_page.call_count == 2
        recovered._fetch_page.side_effect = [{"90002": notices["90002"]}, TimeoutError()]
        found, error, complete = await recovered._fetch({"90001"})
        assert list(found) == ["90002"] and "补查失败" in error and not complete

        async def say(text, user=42, group=None):
            client.sent.clear()
            message = events.MessageEvent("group" if group else "private", user, group, 1,
                                          [events.Segment("text", {"text": text})], text, 1)
            await router.handle(message)
            if client.sent:
                msg = client.sent[-1][1]["message"]
                return events.text_of(events.parse_segments(msg))

        assert "已关注" in await say(" #关注 ＡＩ")
        assert "已经关注" in await say("#关注 ai")
        assert "AI" in await say("#关注列表")
        assert "AI" not in await say("#关注列表", group=100)
        assert await say("#关注 奖学金", user=43) is None
        assert db.notice_tags(43) == {}
        assert router._log_text("  #关注 测试偏好") == "#关注 <正文已隐去>"
        db._conn.close()
        reopened = DB(db_path)
        assert reopened.notice_tags(42) == {"ai": "AI"}
        router.db = plugin.db = reopened
        with patch.object(plugin, "_article_body", AsyncMock(return_value=body)) as get_body:
            messages = await plugin._notice_blocks([notices["90002"]], 42)
            assert "关注命中：AI" in messages[0] and "办理线索" in messages[0]
            get_body.assert_awaited_once()
        with patch.object(plugin, "_article_body", AsyncMock(return_value=[])):
            messages = await plugin._notice_blocks([notices["90002"]], 42)
            assert "关注命中" not in messages[0] and notices["90002"]["url"] in messages[0]
        assert "已取消" in await say("#取消关注 ai")
        assert "还没有" in await say("#关注列表")
        with patch.object(plugin, "_article_body", AsyncMock()) as get_body:
            await plugin._notice_blocks([notices["90002"]], 42)
            get_body.assert_not_called()

        pending = [notices["90001"], notices["90002"]]
        state = {"seen": list(notices), "pending": pending}
        with patch.object(plugin, "_notice_blocks", AsyncMock(return_value=["甲" * 2700, "乙" * 2700])), (
            patch.object(client, "send_private_confirmed", AsyncMock(side_effect=[True, False]))
        ):
            assert await plugin._push_pending(state) == 1
        assert sjtu_notice._read_state()["pending"] == [notices["90002"]]
        reopened._conn.close()

    print("PASS: parsing, silent baseline, retry after restart, dedup, pagination, and owner-only status")
    print("PASS: tag persistence and privacy, body matching, guidance, fallback, and split push retry")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("page", nargs="*", type=Path, help="可选的官网 HTML 样本")
    parser.add_argument("--article", nargs="*", type=Path, default=[], help="可选的官网正文 HTML 样本")
    args = parser.parse_args()
    asyncio.run(main(args.page, args.article))
