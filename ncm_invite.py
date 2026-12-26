"""只读取网易云分享短链的一次重定向，不向分享站发送登录信息。"""

from __future__ import annotations

import asyncio
import html
import re
from urllib.parse import parse_qsl, urlsplit

import aiohttp

LINK_PATTERN = r"(?i)https?://(?:163cn\.tv/|st\.music\.163\.com/listen-together/)|(?:^|[?&\s])roomId="
_URL = re.compile(r"""(?i)https?://[^\s<>"'，。！？、（）【】《》]+""")
_SHORT = re.compile(r"(?i)https://163cn\.tv/([a-z0-9_-]{1,80})/?")
_PATH = re.compile(r"/listen-together/(?:multi)?share(?:/index\.html|/?)")
_HINT = re.compile(r"耳机分你一半|一起听歌吧|一起听邀请|邀请你一起听|来一起听|加入一起听")
_BAD = "未能识别有效的一起听邀请，请重新分享完整邀请或发「/一起听 加入 房间号 邀请人ID」。"


class InviteError(ValueError):
    pass


def _urls(text):
    return [html.unescape(x.rstrip(").,]")) for x in _URL.findall(text)]


def _fields(query):
    try:
        pairs = parse_qsl(query, keep_blank_values=True, max_num_fields=40)
    except ValueError:
        return None
    rooms = [v for k, v in pairs if k.lower() == "roomid"]
    senders = [v for k, v in pairs if k.lower() in {"inviterid", "inviteruid"}]
    if not senders:
        senders = [v for k, v in pairs if k.lower() in {"uid", "userid"}]
    if len(rooms) != 1 or not re.fullmatch(r"[A-Za-z0-9_-]{4,80}", rooms[0]):
        return None
    if senders and (len(senders) != 1 or not re.fullmatch(r"[0-9]{3,20}", senders[0])):
        return None
    return rooms[0], senders[0] if senders else ""


def _official(url):
    if len(url) > 4096 or "\\" in url or any(ord(c) < 32 for c in url):
        return None
    try:
        dest = urlsplit(url)
    except ValueError:
        return None
    if (dest.scheme != "https" or dest.netloc.lower() != "st.music.163.com"
            or not _PATH.fullmatch(dest.path)):
        return None
    return _fields(dest.query)


def parse_together_link(text):
    """只接受单个官方长链或独立的房间参数，禁止跨链接拼接。"""
    urls = _urls(text or "")
    if urls:
        return _official(urls[0]) if len(urls) == 1 else None
    raw = (text or "").strip().lstrip("?")
    if raw.lower().startswith("roomid="):
        return _fields(raw)
    return None


def share_kind(text):
    """普通分享文案不触发。仅裸短链需要查一次才能区分歌曲与邀请。"""
    urls = _urls(text)
    if any(re.match(r"(?i)https?://st\.music\.163\.com/listen-together/", u) for u in urls):
        return "invite"
    if any(re.match(r"(?i)https?://163cn\.tv/", u) for u in urls):
        if _HINT.search(text):
            return "invite"
        if len(urls) == 1 and text == urls[0] and _SHORT.fullmatch(text):
            return "bare"
        return ""
    return "invite" if parse_together_link(text) else ""


async def _redirect(code):
    # 固定站点，只读 Location。不跟跳转，不读页面，不共用网易云登录会话。
    try:
        async with aiohttp.ClientSession(
            cookie_jar=aiohttp.DummyCookieJar(), trust_env=False,
            timeout=aiohttp.ClientTimeout(total=5, connect=3),
        ) as session:
            async with session.get(
                "https://163cn.tv/" + code, allow_redirects=False,
                headers={"User-Agent": "Mozilla/5.0 (Linux; Android 12) AppleWebKit/537.36 Mobile Safari/537.36"},
            ) as response:
                if response.status in {301, 302, 303, 307, 308}:
                    return response.headers.get("Location", "")
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
        raise InviteError("网易云短链暂时无法展开，没有提交进房请求。请稍后重发或改用完整邀请。") from None
    return ""


async def resolve_invite(text):
    if not text or len(text) > 8192:
        raise InviteError(_BAD)
    urls = _urls(text)
    if len(urls) > 1:
        raise InviteError("请单独发送一条网易云一起听邀请，没有提交进房请求。")
    short = _SHORT.fullmatch(urls[0]) if urls else None
    parsed = _official(await _redirect(short[1])) if short else parse_together_link(text)
    if not parsed or not parsed[1]:
        raise InviteError(_BAD)
    return parsed
