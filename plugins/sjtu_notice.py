"""监控上海交通大学官网的公开通知公告。"""

import asyncio
import json
import logging
import re
import sqlite3
import time
from datetime import datetime
from html import unescape
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urljoin, urlsplit

import aiohttp

from bot import events
from bot.router import Plugin
from plugins.notice_guidance import (
    article_paragraphs, message_groups, normalize_tag, notice_guides, owner_notice_tags,
)

log = logging.getLogger("sjtu_notice")
LIST_URL = "https://www.sjtu.edu.cn/tg/index.html"
STATE_PATH = Path(__file__).with_name(".sjtu_notice_state.json")
POLL_INTERVAL = 15 * 60
MAX_CATCHUP_PAGES = 3
MAX_PER_PUSH = 10
MAX_TAGS = 20
MAX_TAG_LENGTH = 24
TAG_COMMANDS = ("#关注", "#取消关注", "#关注列表")
_ROW = re.compile(r"<li\b[^>]*>(.*?)</li>", re.IGNORECASE | re.DOTALL)
_LINK = re.compile(
    r"""<a\b[^>]*\bhref\s*=\s*(['"])(.*?)\1[^>]*>(.*?)</a>""",
    re.IGNORECASE | re.DOTALL,
)
_ARTICLE = re.compile(r"/tg/(\d{4})(\d{2})(\d{2})/(\d+)\.html")
_DATE = re.compile(r"\b(\d{4})\.(\d{2})\.(\d{2})\b")
_TAG = re.compile(r"<[^>]+>")


def _parse_notices(page: str) -> dict[str, dict[str, str]]:
    notices = {}
    for row in _ROW.findall(page):
        link = _LINK.search(row)
        if link is None:
            continue
        url = urlsplit(urljoin(LIST_URL, unescape(link[2])))
        article = _ARTICLE.fullmatch(url.path)
        if url.scheme not in ("http", "https") or url.netloc != "www.sjtu.edu.cn" or article is None:
            continue
        title = " ".join(unescape(_TAG.sub("", link[3])).split())
        if not title:
            continue
        date = _DATE.search(_TAG.sub("", row[link.end():]))
        published = "-".join(date.groups() if date else article.groups()[:3])
        notices.setdefault(article[4], {
            "title": title, "published": published,
            "url": f"https://www.sjtu.edu.cn{url.path}",
        })
    return notices


def _read_state() -> dict:
    try:
        state = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"seen": [], "pending": []}
    if not isinstance(state, dict) or not all(isinstance(state.get(key), list) for key in ("seen", "pending")):
        raise ValueError("官网通知状态文件格式错误")
    return state


def _write_state(state: dict):
    """先写旁路文件，成功后替换旧状态。"""
    temp = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=STATE_PATH.parent,
                                prefix=".sjtu_notice-", suffix=".tmp", delete=False) as f:
            temp = Path(f.name)
            json.dump(state, f, ensure_ascii=False)
        temp.replace(STATE_PATH)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


class SjtuNoticePlugin(Plugin):
    redact_prefixes = ("#关注", "#取消关注")
    COMMANDS = (
        ("#官网状态", "", True, "查看交大官网公告的同步状态"),
        ("#官网检查", "", True, "立即检查交大官网是否有新公告"),
        ("#关注", "<标签>", True, "添加关注标签，适用于校级官网和教务处通知"),
        ("#取消关注", "<标签>", True, "私聊删除校园公告关注标签"),
        ("#关注列表", "", True, "私聊查看校园公告关注标签"),
    )

    def setup(self, router):
        super().setup(router)
        self._checking = asyncio.Lock()
        self._task = asyncio.create_task(self._poll_loop())

    async def _poll_loop(self):
        await asyncio.sleep(10)
        while True:
            await self.check_once()
            await asyncio.sleep(POLL_INTERVAL)

    async def check_once(self) -> str:
        if self._checking.locked():
            return "官网检查正在进行，请稍候。"
        async with self._checking:
            try:
                return await self._check_inner()
            except (OSError, ValueError, KeyError, TypeError):
                log.exception("官网通知状态处理失败")
                return "官网通知状态处理失败，详见机器人日志。"

    async def _check_inner(self) -> str:
        state = _read_state()
        seen = set(state["seen"])
        pending = state["pending"]
        try:
            notices, error, complete = await self._fetch(set(state.get("anchor", seen)))
        except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
            notices, error, complete = {}, self._fetch_error(exc), False
        fresh = notices.keys() - seen
        if notices:
            state["last_ok"] = time.time()
            state["seen"] = sorted(seen | notices.keys())
            if complete:
                state["anchor"] = list(notices)
        if error:
            state["last_error"] = error
            log.warning("官网通知：%s", error)
        else:
            state.pop("last_error", None)

        if notices and not seen:
            _write_state(state)
            log.info("官网通知基线已建立，记录 %d 条，待推送 0 条", len(notices))
            return f"首次同步完成，已记录现有 {len(notices)} 条公告。"

        pending.extend(
            notices[key] for key in sorted(fresh, key=lambda key: (notices[key]["published"], key))
        )
        _write_state(state)
        pushed = await self._push_pending(state)
        result = f"新增 {len(fresh)} 条，已提交推送 {pushed} 条，待推送 {len(pending)} 条。"
        return f"{error}。{result}" if error else result

    @staticmethod
    async def _fetch_page(session, url: str) -> dict:
        async with session.get(url, raise_for_status=True) as response:
            notices = _parse_notices(await response.text())
        if not notices:
            raise ValueError("页面没有可解析的公告")
        return notices

    async def _fetch(self, anchor: set[str]) -> tuple[dict, str | None, bool]:
        timeout = aiohttp.ClientTimeout(total=15)
        headers = {"User-Agent": "SJTU-QQBot/1.0"}
        async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
            notices = await self._fetch_page(session, LIST_URL)
            if not anchor or anchor.intersection(notices):
                return notices, None, True

            # 首页已经没有见过的条目时，有限翻页，以补齐停机期间的新增通知。
            for page in range(2, MAX_CATCHUP_PAGES + 1):
                try:
                    older = await self._fetch_page(session, urljoin(LIST_URL, f"index_{page}.html"))
                except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
                    return notices, f"第 {page} 页补查失败（{self._fetch_error(exc)}）", False
                for key, notice in older.items():
                    notices.setdefault(key, notice)
                if anchor.intersection(older):
                    return notices, None, True
        return notices, f"已检查前 {MAX_CATCHUP_PAGES} 页，尚未找到上次同步的条目", True

    @staticmethod
    def _fetch_error(exc: Exception) -> str:
        if isinstance(exc, aiohttp.ClientResponseError):
            return f"官网请求失败 HTTP {exc.status}"
        if isinstance(exc, TimeoutError):
            return "官网请求超时"
        if isinstance(exc, ValueError):
            return "官网页面解析失败"
        return f"官网连接失败（{type(exc).__name__}）"

    @staticmethod
    async def _article_body(session, url: str) -> list[str]:
        try:
            target = urlsplit(url)
            if (target.scheme != "https" or target.netloc != "www.sjtu.edu.cn"
                    or not _ARTICLE.fullmatch(target.path)):
                return []
            async with session.get(url, allow_redirects=False) as response:
                if response.status != 200:
                    return []
                return article_paragraphs(await response.text())
        except (aiohttp.ClientError, TimeoutError, ValueError, AssertionError):
            return []

    async def _notice_blocks(self, batch: list[dict], owner: int) -> list[str]:
        tags = owner_notice_tags(self.db, owner)
        guides = await notice_guides(batch, tags, self._article_body)
        blocks = []
        for item, guide in zip(batch, guides):
            lines = [f"{item['published']}  {item['title'][:160]}", *guide, item["url"]]
            blocks.append("\n".join(lines))
        return blocks

    async def _push_pending(self, state: dict) -> int:
        pending = state["pending"]
        ws = self.client.ws
        owner = self.cfg.OWNER_QQ
        if not pending or not owner or ws is None or ws.closed:
            return 0
        blocks = await self._notice_blocks(pending[:MAX_PER_PUSH], owner)
        pushed = 0
        for group in message_groups(blocks):
            if self.client.ws is not ws or ws.closed:
                break
            heading = f"📢 上海交大官网 · {len(group)} 条新公告"
            message = self.router.build_message("\n\n".join([heading, *group]))
            ok = await self.client.send_action("send_private_msg", {"user_id": owner, "message": message})
            if not ok:
                break
            await asyncio.sleep(1)
            if self.client.ws is not ws or ws.closed:
                break
            del pending[:len(group)]
            _write_state(state)
            pushed += len(group)
        if pushed:
            log.info("官网通知已提交推送 %d 条，剩余 %d 条", pushed, len(pending))
        return pushed

    async def _manage_tag(self, ev: events.MessageEvent, command: str, arg: str):
        if not self.router.is_owner(ev.user_id):
            return
        if ev.message_type != "private":
            await self.router.reply(ev, "请私聊管理关注标签。")
            return

        owner = ev.user_id
        if command == "#关注列表":
            tags = self.db.notice_tags(owner)
            reply = "校园公告关注标签\n" + "\n".join(f"· {tag}" for tag in tags.values()) if tags else (
                "还没有关注标签。可以发「#关注 奖学金」添加。"
            )
        else:
            label = normalize_tag(arg)
            key = label.casefold()
            if not label or len(label) > MAX_TAG_LENGTH or not any(ch.isalnum() for ch in label):
                reply = f"请填写 1–{MAX_TAG_LENGTH} 个字符的标签，例如「{command} 奖学金」。"
            elif command == "#取消关注":
                if self.db.remove_notice_tag(owner, key):
                    reply = f"已取消关注「{label}」。"
                else:
                    reply = f"关注列表中没有「{label}」。"
            else:
                tags = self.db.notice_tags(owner)
                if key in tags:
                    reply = f"已经关注「{tags[key]}」。"
                elif len(tags) >= MAX_TAGS:
                    reply = f"最多关注 {MAX_TAGS} 个标签，可以先取消一个再添加。"
                else:
                    self.db.add_notice_tag(owner, key, label)
                    reply = f"已关注「{label}」。命中的交大官网和教务处新公告会附上指引。"
        await self.router.reply(ev, self.router.build_message(reply))

    async def on_message(self, ev: events.MessageEvent) -> bool:
        command = events.text_of(ev.segments).strip()
        parts = command.split(maxsplit=1)
        if parts and parts[0] in TAG_COMMANDS:
            try:
                await self._manage_tag(ev, parts[0], parts[1] if len(parts) > 1 else "")
            except sqlite3.Error:
                log.exception("官网关注标签操作失败")
                await self.router.reply(ev, "关注标签暂时无法保存或读取，请稍后再试。")
            return True
        if command not in ("#官网状态", "#官网检查"):
            return False
        if not self.router.is_owner(ev.user_id):
            return True
        if command == "#官网检查":
            if self.router.in_cooldown("sjtu_notice_check", 60):
                await self.router.reply(ev, "请间隔一分钟再手动检查官网。")
            else:
                result = await self.check_once()
                await self.router.reply(ev, f"交大官网｜{result}")
            return True
        try:
            state = _read_state()
            last_ok = state.get("last_ok")
            last_sync = datetime.fromtimestamp(last_ok).strftime("%m-%d %H:%M") if last_ok else "尚未同步"
            lines = [
                "📢 上海交大官网通知公告",
                f"最近成功读取：{last_sync}",
                f"累计记录：{len(state['seen'])} 条｜待推送：{len(state['pending'])} 条",
            ]
            if state.get("last_error"):
                lines.append(f"最近情况：{state['last_error']}")
            lines.append(LIST_URL)
            await self.router.reply(ev, "\n".join(lines))
        except (OSError, ValueError, KeyError, TypeError):
            log.exception("无法读取官网通知状态")
            await self.router.reply(ev, "无法读取官网通知状态，详见机器人日志。")
        return True
