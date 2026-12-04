"""从校园公告提取关注标签、命中依据和办理线索。"""

import asyncio
import logging
import re
import sqlite3
import unicodedata
from html.parser import HTMLParser

import aiohttp

log = logging.getLogger("notice_guidance")
_BLOCKS = {"address", "blockquote", "br", "div", "h1", "h2", "h3", "h4", "li", "p", "td", "th"}
_DATE = re.compile(r"\d{1,2}\s*月\s*\d{1,2}\s*[日号]|20\d{2}[-/.]\d{1,2}[-/.]\d{1,2}")
_DEADLINE = re.compile(
    r"截止(?:日期|时间|至|为|到)|(?:报名|申报|申请|登记|提交|选课|退课)\s*(?:截止|截至)"
    r"|(?:于|在).{0,30}(?:之前|前)完成(?:申报|申请|提交)?"
)
_WINDOW = re.compile(
    r"(?:报名|申报|申请|登记|提交|投票|选课|试选|退课|退选|考试|评教|办理)(?:起止)?(?:时间|日期)|即日起"
)
_ELIGIBILITY = re.compile(
    r"(?:评选|申报|申请|报名|征集|资助|招募|面向|考试)对象\s*[:：]|"
    r"(?:申请人|申报人|报名者)(?:须|应|需|为)|面向(?:全校|本校|在校)"
)
_METHOD = re.compile(
    r"扫描二维码|扫码|填写链接|发送至|登[录陆].{0,24}(?:系统|平台|服务网)|"
    r"(?:报名|办理|选课|退课|退选|评教)(?:方式|入口|路径|办法)\s*[:：]\s*\S|"
    r"填写.{0,35}(?:申请表|报名表|登记表|申报书)|"
    r"提交.{0,35}(?:材料|申请表|申请书|申报书|报名表)"
)


def normalize_tag(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).split())


class _ArticleText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.div_depth = 0
        self.paragraphs: list[str] = []
        self.parts: list[str] = []
        self.ignored = False

    def _finish_paragraph(self):
        text = " ".join("".join(self.parts).split())
        if text:
            self.paragraphs.append(text)
        self.parts.clear()

    def handle_starttag(self, tag, attrs):
        if not self.div_depth:
            attr = dict(attrs)
            classes = (attr.get("class") or "").split()
            if tag == "div" and (attr.get("id") == "vsb_content"
                                 or "Article_content" in classes or "v_news_content" in classes):
                self.div_depth = 1
            return
        if tag in ("script", "style"):
            self.ignored = True
        if tag in _BLOCKS:
            self._finish_paragraph()
        if tag == "div":
            self.div_depth += 1

    def handle_endtag(self, tag):
        if not self.div_depth:
            return
        if tag in ("script", "style"):
            self.ignored = False
        if tag in _BLOCKS:
            self._finish_paragraph()
        if tag == "div":
            self.div_depth -= 1

    def handle_data(self, data):
        if self.div_depth and not self.ignored:
            self.parts.append(data)


def article_paragraphs(html: str) -> list[str]:
    parser = _ArticleText()
    parser.feed(html)
    parser.close()
    return parser.paragraphs


def _tag_pattern(key: str) -> re.Pattern:
    pattern = re.escape(key)
    if key.isascii():
        pattern = rf"(?<![a-z0-9]){pattern}(?![a-z0-9])"
    return re.compile(pattern)


def _excerpt(text: str, at: int = 0, *, limit: int = 105) -> str:
    if len(text) <= limit:
        return text
    start = max(0, at - 22)
    end = min(start + limit, len(text))
    return ("…" if start else "") + text[start:end] + ("…" if end < len(text) else "")


def _clue(sentences: list[str], marker: re.Pattern, *, dated: bool = False) -> str:
    for text in sentences:
        match = marker.search(text)
        if match and (not dated or _DATE.search(text)):
            return _excerpt(text, match.start())
    return ""


def guidance_lines(title: str, paragraphs: list[str], tags: dict[str, str], *,
                   from_summary: bool = False) -> list[str]:
    sentences = [
        part.strip()
        for paragraph in paragraphs
        for part in re.split(r"(?<=[。！？；])", paragraph)
        if part.strip()
    ]
    normalized = [normalize_tag(text).casefold() for text in sentences]
    title_key = normalize_tag(title).casefold()
    matches = []
    evidence = ""
    for key, label in tags.items():
        pattern = _tag_pattern(key)
        hit = next(
            ((text, match.start()) for text, comparable in zip(sentences, normalized)
             if (match := pattern.search(comparable))),
            None,
        )
        if hit or pattern.search(title_key):
            matches.append(label)
            if hit and not evidence:
                evidence = _excerpt(*hit)

    if not matches:
        return []
    labels = "、".join(matches[:4])
    if len(matches) > 4:
        labels += f" 等 {len(matches)} 个"
    lines = [f"关注命中：{labels}"]
    basis = "列表摘要依据" if from_summary else "正文依据"
    lines.append(f"{basis}：{evidence}" if evidence else "匹配依据：公告标题")
    if not paragraphs:
        return lines + ["正文暂未读取，请打开原文查看办理要求。"]

    deadline = _clue(sentences, _DEADLINE, dated=True) or _clue(sentences, _WINDOW, dated=True)
    eligibility = _clue(sentences, _ELIGIBILITY)
    method = _clue(sentences, _METHOD)
    if deadline:
        lines.append(f"时间要求：{deadline}")
    if eligibility:
        lines.append(f"先核对资格：{eligibility}")
    if method:
        lines.append(f"办理线索：{method}")
    if not (deadline or eligibility or method):
        lines.append("下一步：打开原文，核对与你相关的安排。")
    if from_summary:
        lines.append("指引来自列表摘要，请打开原文核对完整安排。")
    return lines


def owner_notice_tags(db, owner: int) -> dict[str, str]:
    try:
        return db.notice_tags(owner)
    except sqlite3.Error:
        log.exception("读取公告关注标签失败")
        return {}


async def notice_guides(notices: list[dict], tags: dict[str, str], read_body) -> list[list[str]]:
    if not tags:
        return [[] for _ in notices]

    timeout = aiohttp.ClientTimeout(total=10)
    connector = aiohttp.TCPConnector(limit_per_host=3)
    headers = {"User-Agent": "SJTU-QQBot/1.0"}
    async with aiohttp.ClientSession(timeout=timeout, connector=connector, headers=headers) as session:
        # 大批补推最多读取十篇正文，其余使用随列表取得的摘要。
        bodies = await asyncio.gather(*(read_body(session, item["url"]) for item in notices[:10]))

    guides = []
    for idx, item in enumerate(notices):
        body = bodies[idx] if idx < len(bodies) else []
        summary = item.get("summary") if not body else None
        guides.append(guidance_lines(
            item["title"], [summary] if summary else body, tags, from_summary=bool(summary)
        ))
    return guides


def message_groups(blocks: list[str]):
    group = []
    size = 0
    for block in blocks:
        if group and size + len(block) > 2800:
            yield group
            group = []
            size = 0
        group.append(block)
        size += len(block) + 2
    if group:
        yield group
