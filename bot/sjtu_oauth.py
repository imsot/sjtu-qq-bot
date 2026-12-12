"""本机保存和续期仅供 QQ Bot 所有者使用的交大课表授权。"""

import json
from .secure import unseal, protected, transform
import os
import time
from pathlib import Path
from tempfile import NamedTemporaryFile

AUTHORIZE_URL = "https://jaccount.sjtu.edu.cn/oauth2/authorize"
TOKEN_URL = "https://jaccount.sjtu.edu.cn/oauth2/token"
REDIRECT_URI = "http://127.0.0.1:37220/callback"
TOKEN_PATH = Path(__file__).resolve().parent.parent / "data" / "sjtu_lessons_token.json"


class LessonsError(Exception):
    pass


def client_credentials() -> tuple[str, str]:
    return os.getenv("SJTU_OAUTH_CLIENT_ID", "").strip(), unseal(os.getenv("SJTU_OAUTH_CLIENT_SECRET", "")).strip()


def save_token(owner: int, client_id: str, payload: dict, old_refresh: str = "") -> str:
    access = payload.get("access_token")
    if not isinstance(access, str) or not access or any(ch.isspace() for ch in access):
        raise LessonsError("交大授权服务没有返回有效的访问令牌。")
    try:
        expires = int(payload.get("expires_in") or 0)
    except (ValueError, TypeError) as exc:
        raise LessonsError("交大授权服务返回了无效的令牌有效期。") from exc
    record = {
        "owner": owner, "client_id": client_id, "access_token": access,
        "refresh_token": payload.get("refresh_token") or old_refresh,
        "expires_at": time.time() + expires if expires > 0 else 0,
    }
    TOKEN_PATH.parent.mkdir(parents=True, exist_ok=True)
    temp = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=TOKEN_PATH.parent,
                                delete=False) as f:
            temp = Path(f.name)
            json.dump(protected(record), f)
        temp.replace(TOKEN_PATH)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)
    return access


async def request_token(session, credentials: tuple[str, str], **params) -> dict:
    client_id, secret = credentials
    async with session.post(TOKEN_URL, allow_redirects=False,
                            data={**params, "client_id": client_id, "client_secret": secret}) as response:
        if response.status != 200:
            raise LessonsError("交大授权请求未通过，请检查应用权限或重新授权。")
        payload = await response.json(content_type=None)
        if not isinstance(payload, dict) or payload.get("error"):
            raise LessonsError("交大授权请求未通过，请检查应用权限或重新授权。")
        return payload


async def access_token(session, owner: int, *, refresh: bool = False) -> str:
    # 已通过正式应用取得的用户令牌也可以在本机配置。
    external = unseal(os.getenv("SJTU_LESSONS_ACCESS_TOKEN", "")).strip()
    if external:
        if refresh:
            raise LessonsError("已配置的课表令牌未通过授权，请更新本机令牌。")
        return external
    creds = client_credentials()
    try:
        saved = json.loads(TOKEN_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise LessonsError("课表尚未授权。请在运行机器人的电脑上配置交大 OAuth 并运行 authorize_sjtu.py。") from None
    if not isinstance(saved, dict) or saved.get("owner") != owner or saved.get("client_id") != creds[0]:
        raise LessonsError("本机课表授权与当前应用或 QQ 所有者不一致，请重新授权。")
    saved = transform(saved, unseal)
    expires = saved.get("expires_at") or 0
    if not refresh and saved.get("access_token") and (not expires or expires > time.time() + 30):
        return saved["access_token"]
    if not saved.get("refresh_token") or not all(creds):
        raise LessonsError("课表授权已失效，请在本机重新授权。")
    payload = await request_token(session, creds, grant_type="refresh_token", refresh_token=saved["refresh_token"])
    return save_token(owner, creds[0], payload, saved["refresh_token"])
