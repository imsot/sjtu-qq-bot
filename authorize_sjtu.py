"""为本机 QQ Bot 获取经 jAccount 同意的 lessons 授权。

申请的交大应用须允许 lessons 权限，并将 REDIRECT_URI 注册为回调地址。
在本机 .env 填写 SJTU_OAUTH_CLIENT_ID 和 SJTU_OAUTH_CLIENT_SECRET 后，
从这台电脑运行 python authorize_sjtu.py，然后在油猴菜单中授权或打开输出的链接。
"""

import asyncio
import secrets
from urllib.parse import urlencode, urlsplit

from aiohttp import ClientError, ClientSession, ClientTimeout, web

from bot.config import Config
from bot.sjtu_oauth import (
    AUTHORIZE_URL, REDIRECT_URI, LessonsError, client_credentials, request_token, save_token,
)


async def authorize() -> int:
    owner = Config().OWNER_QQ
    credentials = client_credentials()
    if not owner or not all(credentials):
        print("请在本机 .env 配置 OWNER_QQ、SJTU_OAUTH_CLIENT_ID 和 SJTU_OAUTH_CLIENT_SECRET。")
        return 1
    state = secrets.token_urlsafe(32)
    result = asyncio.get_running_loop().create_future()
    used = False
    query = urlencode({"client_id": credentials[0], "redirect_uri": REDIRECT_URI,
                       "scope": "lessons", "response_type": "code", "state": state})
    authorization_url = f"{AUTHORIZE_URL}?{query}"

    async def start(_request):
        if used:
            raise web.HTTPBadRequest(text="本次授权已使用，请重新启动本机授权程序。")
        raise web.HTTPFound(authorization_url, headers={
            "Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
        })

    async def callback(request):
        nonlocal used
        if used or not secrets.compare_digest(request.query.get("state", "").encode(), state.encode()):
            raise web.HTTPBadRequest(text="授权状态无效，请从本机程序输出的链接开始。")
        used = True
        code = request.query.get("code")
        ok = False
        if code and not request.query.get("error"):
            try:
                async with ClientSession(timeout=ClientTimeout(total=12)) as session:
                    payload = await request_token(session, credentials, grant_type="authorization_code",
                                                  code=code, redirect_uri=REDIRECT_URI)
                save_token(owner, credentials[0], payload)
                ok = True
            except (ClientError, OSError, TimeoutError, ValueError, LessonsError):
                pass
        reply = "课表授权已保存，可以关闭此页。" if ok else "授权未完成，请检查应用权限及回调地址后重试。"
        response = web.Response(text=reply, headers={"Cache-Control": "no-store"})
        await response.prepare(request)
        await response.write_eof()
        if not result.done():
            result.set_result(ok)
        return response

    redirect = urlsplit(REDIRECT_URI)
    app = web.Application()
    app.router.add_get("/start", start)
    app.router.add_get(redirect.path, callback)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    try:
        await web.TCPSite(runner, redirect.hostname, redirect.port).start()
        print("请在教学信息服务网的油猴菜单选择「给 QQ Bot 授权读取课表」，也可以打开以下链接：", flush=True)
        print(authorization_url, flush=True)
        ok = await asyncio.wait_for(result, timeout=180)
        print("课表授权已完成。" if ok else "课表授权未完成。")
        return 0 if ok else 1
    except (TimeoutError, OSError):
        print("授权超时或本机回调端口无法启动。")
        return 1
    finally:
        await runner.cleanup()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(authorize()))
