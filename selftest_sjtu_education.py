"""验证教务查询命令、课表权限和 OAuth 请求，不使用真实凭证。"""

import asyncio
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from bot import events, sjtu_oauth
from bot.router import Router
from plugins import sjtu_education as edu


class Response:
    def __init__(self, data=None, status=200):
        self.data = data
        self.status = status

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def json(self, **kwargs):
        return self.data

    async def read(self):
        return b""


class Client:
    async def send_action(self, action, params):
        self.text = events.text_of(events.parse_segments(params["message"]))


async def main():
    row = {"jgmc": "计算机学院", "ejzymc": "计算机科学与技术", "ejzydm": "example"}
    now = datetime(2026, 12, 4, 9, 0, tzinfo=edu.SHANGHAI)
    lessons = [{
        "course": {"name": "数据结构"},
        "classes": [
            {"schedule": {"day": 4, "period": 2, "start": int(now.timestamp())},
             "classroom": {"name": "东上院"}},
            {"schedule": {"day": 12, "period": 5}},
        ],
    }]
    calls = []

    def mock_post(url, **kwargs):
        calls.append((url, kwargs))
        page = kwargs["data"]["queryModel.currentPage"]
        return Response({"items": [row], "totalResult": 2 if page == "1" else 2})

    fetched = await edu.fetch_plans(SimpleNamespace(get=lambda *a, **k: Response(), post=mock_post), "2025")
    assert len(fetched) == 2 and calls[1][1]["data"]["queryModel.currentPage"] == "2"
    assert any("jxzxjhxx_id=example" in line for line in edu.plan_lines(fetched, "2025", "计算机"))

    replies = iter([Response(status=401), Response({"errno": 0, "entities": lessons})])
    calls.clear()

    def mock_get(url, **kwargs):
        calls.append((url, kwargs))
        return next(replies)

    with patch.object(edu, "access_token", AsyncMock(side_effect=["before", "after"])):
        assert await edu.fetch_lessons(SimpleNamespace(get=mock_get), 42, "2026-2027-1") == lessons
    assert calls[1][1]["headers"]["Authorization"] == "Bearer after"
    assert "2026-2027-1" in calls[0][0]
    assert "09:00" in "\n".join(edu.schedule_lines(lessons, today=now.date()))
    assert "缺少具体日期" in "\n".join(edu.schedule_lines(lessons, today=now.date()))
    assert "周五 第 3 节起" in "\n".join(edu.schedule_lines(lessons))

    friday_evening = now.replace(hour=20)
    monday = now + timedelta(days=3, hours=1)
    monday_class = {
        "schedule": {"start": int(monday.timestamp()), "finish": int((monday + timedelta(hours=1)).timestamp())},
        "classroom": {"name": "东中院"},
    }
    upcoming = [
        {"name": "数值分析", "classes": [{"schedule": {"start": int((monday + timedelta(hours=2)).timestamp())}}]},
        {"name": "线性代数", "classes": [monday_class, monday_class]},
        {"name": "离散数学", "classes": [monday_class]},
        *lessons,
    ]
    result = "\n".join(edu.next_class_lines(upcoming, now=friday_evening))
    assert "12-07 周一" in result and "10:00–11:00" in result and "东中院" in result
    assert "距上课还有 2 天 14 小时" in result and "缺少具体日期" in result
    assert result.count("线性代数") == 1 and "离散数学" in result
    assert "数据结构" not in result and "数值分析" not in result
    assert "下一节课（已知时间）" in result
    assert "现在开始" in edu.next_class_lines(lessons, now=now)
    assert "不到 1 分钟" in "\n".join(edu.next_class_lines(lessons, now=now - timedelta(seconds=30)))
    assert "没有查到待上的课" in edu.next_class_lines([], now=now)[0]
    assert "带具体开课时间" in edu.next_class_lines(lessons, now=friday_evening)[0]

    with tempfile.TemporaryDirectory() as folder, patch.object(
        sjtu_oauth, "TOKEN_PATH", Path(folder) / "token.json"
    ), patch.dict("os.environ", {"SJTU_LESSONS_ACCESS_TOKEN": ""}):
        with patch.object(sjtu_oauth, "client_credentials", return_value=("test-client", "test-secret")):
            credentials = sjtu_oauth.client_credentials()
            source = SimpleNamespace(post=lambda url, **kw: Response({"access_token": "test-access",
                                                                      "refresh_token": "test-refresh",
                                                                      "expires_in": 1800}))
            payload = await sjtu_oauth.request_token(source, credentials, grant_type="authorization_code", code="test")
            sjtu_oauth.save_token(42, credentials[0], payload)
            assert await sjtu_oauth.access_token(None, 42) == "test-access"
            with patch.object(sjtu_oauth, "request_token", AsyncMock(return_value={"access_token": "renewed"})) as refresh:
                assert await sjtu_oauth.access_token(None, 42, refresh=True) == "renewed"
                assert refresh.call_args.kwargs["grant_type"] == "refresh_token"
            try:
                await sjtu_oauth.access_token(None, 43)
            except sjtu_oauth.LessonsError:
                pass
            else:
                raise AssertionError("accepted another QQ owner's authorization")

    client = Client()
    router = Router(client, None, SimpleNamespace(OWNER_QQ=42))
    router.register(edu.SjtuEducationPlugin())

    async def say(text, user, group=None):
        client.text = ""
        event = events.MessageEvent(
            "group" if group else "private", user, group, 1,
            [events.Segment("text", {"text": text})], text, 99,
        )
        await router.handle(event)
        return client.text

    with (tempfile.TemporaryDirectory() as folder,
          patch.object(edu, "LOCAL_TIMETABLE_PATH", Path(folder) / "sjtu_timetable.txt"),
          patch.object(edu, "fetch_plans", AsyncMock(return_value=[row])),
          patch.object(edu, "fetch_lessons", AsyncMock(return_value=upcoming)) as fetch,
          patch.object(edu, "datetime", wraps=datetime) as clock):
        clock.now.return_value = friday_evening
        assert "计算机科学与技术" in await say("查一下2025级计算机的培养计划", 43)
        assert "数据结构" not in await say("#课表", 43)
        assert "请私聊" in await say("#课表", 42, group=100)
        assert await say("#下一节课", 43) == ""
        assert "请私聊" in await say("下一节在哪？", 42, group=100)
        assert "用法" in await say("#下一节课 明天", 42)
        fetch.assert_not_awaited()
        assert "数据结构" in await say("#课表", 42)
        assert "数据结构" in await say("#今日课表", 42)
        assert "线性代数" in await say("#下一节课", 42)
        assert "线性代数" in await say("下一节在哪？", 42)
        fetch.reset_mock()
        fetch.side_effect = edu.LessonsError("课表尚未授权")
        assert "课表尚未授权" in await say("#下一节课", 42)
        fetch.assert_awaited_once()
        fetch.reset_mock()
        edu.LOCAL_TIMETABLE_PATH.write_text(
            "2026-12-04 | 09:00 | 10:00 | 已开课 | 东上院101\n"
            "2026-12-07 | 10:00 | 11:40 | 数据库 | 东上院102\n"
            "2026-12-08 | 12:00 | | 计算机网络 |\n",
            encoding="utf-8-sig",
        )
        assert await say("#下一节课", 43) == ""
        assert "请私聊" in await say("#下一节课", 42, group=100)
        result = await say("下一节在哪？", 42)
        assert "数据库" in result and "10:00–11:40" in result and "东上院102" in result
        assert "来自本地课表" in result and "已开课" not in result
        clock.now.return_value = monday + timedelta(minutes=1)
        result = await say("#下一节课", 42)
        assert "12:00" in result and "计算机网络" in result and "地点暂缺" in result
        edu.LOCAL_TIMETABLE_PATH.write_text("2026-12-07 | 11:00 | 10:00 | 数据库 |", encoding="utf-8")
        assert "第 1 行格式有误" in await say("#下一节课", 42)
        edu.LOCAL_TIMETABLE_PATH.write_text("", encoding="utf-8")
        assert "没有查到待上的课" in await say("#下一节课", 42)
        fetch.assert_not_awaited()
    print("PASS: plan pagination, token refresh, owner-only timetable, and local/online next class lookup")


if __name__ == "__main__":
    asyncio.run(main())
