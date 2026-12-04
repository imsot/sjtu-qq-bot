"""验证教务查询命令、课表权限和 OAuth 请求，不使用真实凭证。"""

import asyncio
import tempfile
from datetime import datetime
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

    with patch.object(edu, "fetch_plans", AsyncMock(return_value=[row])), (
        patch.object(edu, "fetch_lessons", AsyncMock(return_value=lessons))
    ):
        assert "计算机科学与技术" in await say("查一下2025级计算机的培养计划", 43)
        assert "数据结构" not in await say("#课表", 43)
        assert "请私聊" in await say("#课表", 42, group=100)
        assert "数据结构" in await say("#课表", 42)
    print("PASS: plan pagination, natural command, owner-only timetable, and token refresh")


if __name__ == "__main__":
    asyncio.run(main())
