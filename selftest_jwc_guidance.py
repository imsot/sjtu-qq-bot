"""离线验证教务处通知复用已有关注标签和指引。"""

import argparse
import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from bot import events
from bot.db import DB
from bot.router import Router
from plugins import jwc
from plugins.notice_guidance import article_paragraphs, guidance_lines


async def main(samples: list[Path]):
    for path in samples:
        paragraphs = article_paragraphs(path.read_text(encoding="utf-8"))
        tags = {"选课": "选课", "申报": "申报"}
        guides = guidance_lines("公告样本", paragraphs, tags)
        assert paragraphs and any(line.startswith("正文依据") for line in guides), path
        assert any(line.startswith("时间要求") for line in guides), path
        print(f"教务处正文 {path.name}：已核验正文命中和时间提取")

    db = DB(":memory:")
    router = Router(SimpleNamespace(ws=object()), db, SimpleNamespace(OWNER_QQ=42))
    plugin = jwc.JwcPlugin()
    plugin.setup(router)
    plugin._task.cancel()
    item = {
        "key": "n90001", "title": "春季学期教学安排",
        "url": "https://jwc.sjtu.edu.cn/info/1027/90001.htm", "date": "2026-12-01",
        "summary": "试选时间：12月14日13:00起，请登录教学信息服务网选课。",
    }
    notifications = [(item["key"], "教学运行", item)]

    with (
        patch.object(plugin, "_article_body", AsyncMock()) as read_body,
        patch.object(plugin, "_push", AsyncMock(return_value=True)) as send,
        patch.object(jwc, "SLEEP_BETWEEN_MSGS", 0),
    ):
        seen = set()
        assert await plugin._push_fresh(notifications, seen, limit=10) == 1
        assert seen == {"n90001"}
        assert "关注命中" not in send.call_args.args[0]
        read_body.assert_not_called()

        db.add_notice_tag(42, "选课", "选课")
        read_body.return_value = ["本次选课使用教学信息服务网。", "试选时间：12月14日13:00至12月16日09:00。"]
        seen.clear()
        assert await plugin._push_fresh(notifications, seen, limit=10) == 1
        text = events.text_of(events.parse_segments(send.call_args.args[0]))
        assert "关注命中：选课" in text and "正文依据：" in text and "时间要求：" in text

        read_body.return_value = []
        seen.clear()
        assert await plugin._push_fresh(notifications, seen, limit=10) == 1
        text = events.text_of(events.parse_segments(send.call_args.args[0]))
        assert "列表摘要依据：" in text and "来自列表摘要" in text and "时间要求：" in text

        send.return_value = False
        seen.clear()
        assert await plugin._push_fresh(notifications, seen, limit=10) == 0
        assert not seen

    with patch.object(plugin, "_fetch", AsyncMock(return_value=("仅限校内访问", None))) as fetch:
        assert await plugin._article_body(None, item["url"]) == []
        assert fetch.call_args.kwargs == {"allow_redirects": False}
        fetch.reset_mock()
        assert await plugin._article_body(None, "https://news.example.invalid/a") == []
        fetch.assert_not_called()

    batch = [(str(idx), "教学运行", item) for idx in range(12)]
    seen = set()
    with (
        patch.object(jwc, "notice_guides", AsyncMock(return_value=[["指引" * 220] for _ in batch])),
        patch.object(plugin, "_push", AsyncMock(side_effect=[True, False])),
        patch.object(jwc, "SLEEP_BETWEEN_MSGS", 0),
    ):
        sent = await plugin._push_fresh(batch, seen, limit=10)
        assert 0 < sent == len(seen) < len(batch) and "11" in seen and "0" not in seen

    db._conn.close()
    print("PASS: shared tags, public article and summary guidance, blocked article fallback, and batch retry")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("sample", nargs="*", type=Path, help="可选的教务处正文 HTML 样本")
    asyncio.run(main(parser.parse_args().sample))
