"""Opt-in Windows current-user DPAPI for local application secrets."""
import base64
import json
import os
import tempfile
from pathlib import Path

PREFIX = "dpapi:v1:"
ROOT = Path(__file__).resolve().parents[1]
FIELDS = {"token", "cookie", "sync_secret", "sessdata", "ticket", "refresh_token", "access_token"}


def unseal(value):
    if not isinstance(value, str) or not value.startswith(PREFIX):
        return value
    import win32crypt
    return win32crypt.CryptUnprotectData(base64.b64decode(value[len(PREFIX):]), None, None, None, 1)[1].decode()


def seal(value):
    if not isinstance(value, str) or not value or value.startswith(PREFIX):
        return value
    import win32crypt
    cipher = win32crypt.CryptProtectData(value.encode(), "QQBot", None, None, None, 1)
    encoded = PREFIX + base64.b64encode(cipher).decode()
    if unseal(encoded) != value:
        raise RuntimeError("凭证加密验证失败")
    return encoded


def transform(record, fn):
    return {k: fn(v) if k in FIELDS else v for k, v in record.items()}


def protected(record):
    return transform(record, seal) if (ROOT / "data/.dpapi").exists() else record


def atomic_json(path, data):
    path = Path(path)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf8") as stream:
        temp = Path(stream.name)
        json.dump(protected(data), stream, ensure_ascii=False, indent=2)
    try:
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def migrate():
    root = ROOT
    from dotenv import dotenv_values, set_key
    # Run while the bot is stopped, after making a private backup.
    (root / "data").mkdir(exist_ok=True)
    seal("roundtrip")
    (root / "data/.dpapi").touch()
    for name in ("canvas", "bilibili", "aihaoke", "sjtu_academic"):
        path = root / "plugins" / (name + ".json")
        if path.exists():
            atomic_json(path, json.loads(path.read_text("utf-8-sig")))
    token = root / "data/sjtu_lessons_token.json"
    if token.exists():
        atomic_json(token, json.loads(token.read_text("utf-8-sig")))
    env = root / ".env"
    if env.exists():
        for key, value in dotenv_values(env, interpolate=False).items():
            if key.endswith(("_API_KEY", "_TOKEN", "_SECRET")) and value and not value.startswith(PREFIX):
                if "${" in value:
                    raise ValueError("请先将环境变量引用改为独立设置")
                set_key(str(env), key, seal(value), quote_mode="never")


if __name__ == "__main__":
    migrate()
