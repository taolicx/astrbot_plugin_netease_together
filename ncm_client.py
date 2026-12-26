"""网易云音乐异步 HTTP 客户端。

设计原则：
- 只依赖 ``aiohttp`` 与标准库，不引入任何加密/签名实现，方便在 Docker / VPS 里跑。
- 使用网易云音乐 HTTPS 接口。聊天室凭据只用于当前已登录账号的房间。
- 登录态只认 ``MUSIC_U``；写操作再需要 ``__csrf``，从 Cookie 里直接取。
- 所有需要登录的接口在没有 Cookie 时抛 :class:`NcmAuthRequired`，由上层转成人话。

接口清单参考：
- ``https://github.com/zbqbbm/netease-listen-together-mcp``（MCP 版，桌面端 CDP + HTTP）
- 本项目 ``VPS-HTTP.md`` 里验证过的一起听 HTTP 流程
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import secrets
import time
from typing import Any, Dict, List, Optional, Tuple

import aiohttp

try:  # 包内加载
    from . import eapi as eapi_crypto
except ImportError:  # 目录直载（AstrBot 把插件当独立模块时）
    import eapi as eapi_crypto  # type: ignore

MUSIC_BASE = "https://music.163.com"


def _msg_content(msg: Dict[str, Any]) -> Dict[str, Any]:
    """私信体是 JSON 字符串，解析失败就当普通文本。"""
    raw = msg.get("msg") or ""
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {"msg": raw}
    except Exception:
        return {"msg": raw}

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
)

# 网易云部分接口对国内/海外 IP 有差异，这两个参数只影响返回内容的地区策略。
DEFAULT_EXTRA_COOKIE = "os=pc; appver=2.10.6; channel=netease"


class NcmError(Exception):
    """接口调用失败（网络、风控、参数错误）。"""


class NcmBusinessError(NcmError):
    """保留业务码，供调用方区分状态拒绝和传输故障。"""

    def __init__(self, action: str, code: Any):
        self.code = str(code)
        super().__init__(f"{action}未获服务端确认（code={self.code}）。")


class NcmAuthRequired(NcmError):
    """该操作需要登录 Cookie。"""


# --------------------------------------------------------------------------- #
# 小工具
# --------------------------------------------------------------------------- #
def _check_http(status: int, path: str) -> None:
    if not 200 <= status < 300:
        raise NcmError(f"接口 {path} 返回 HTTP {status}，请稍后重试。")


def _check_result(data: Dict[str, Any], action: str) -> None:
    """只有明确成功才能改变本地状态。HTTP 200 也可能携带业务错误。"""
    code = str(data.get("code"))
    if code == "301":
        raise NcmAuthRequired(f"{action}需要重新登录，请私聊发送 /ncm 扫码。")
    if code not in ("0", "200") or data.get("success") is False:
        raise NcmBusinessError(action, code)


def _check_exit(data: Dict[str, Any]) -> Dict[str, Any]:
    _check_result(data, "退出一起听")
    result = data.get("data")
    rejected = isinstance(result, dict) and (
        result.get("result") is False or result.get("success") is False
    )
    if result is False or data.get("result") is False or rejected:
        raise NcmError("服务端未确认退出一起听。")
    return data


def cookie_value(cookie: str, key: str) -> str:
    """从 ``a=1; b=2`` 形式的 Cookie 串里取某个键。"""
    for part in (cookie or "").split(";"):
        part = part.strip()
        if part.startswith(key + "="):
            return part.split("=", 1)[1].strip().strip('"')
    return ""


def cookie_jar(cookie: str) -> Dict[str, str]:
    """把 Cookie 串拆成 dict（eapi 的 header 需要按键取值）。"""
    jar: Dict[str, str] = {}
    for part in (cookie or "").split(";"):
        part = part.strip()
        if "=" not in part:
            continue
        key, value = part.split("=", 1)
        key = key.strip()
        if key:
            jar[key] = value.strip().strip('"')
    return jar


def cookie_string(jar: Dict[str, str]) -> str:
    return "; ".join("{}={}".format(k, v) for k, v in jar.items() if v)


def md5_hex(text: str) -> str:
    return hashlib.md5(str(text).encode("utf-8")).hexdigest()


def normalize_song(raw: Any) -> Optional[Dict[str, Any]]:
    """把 web / cloudsearch / v3 三种歌曲结构压成统一形状。"""
    if not isinstance(raw, dict):
        return None
    song_id = raw.get("id") or raw.get("songId")
    if not song_id:
        return None
    artists_raw = raw.get("artists") or raw.get("ar") or []
    album_raw = raw.get("album") or raw.get("al") or {}
    if not isinstance(album_raw, dict):
        album_raw = {}
    duration = raw.get("duration") or raw.get("dt") or 0
    pic = album_raw.get("picUrl") or raw.get("picUrl") or ""
    return {
        "id": str(song_id),
        "name": str(raw.get("name") or ""),
        "artists": [
            str(a.get("name") or "") for a in artists_raw if isinstance(a, dict)
        ],
        "album": str(album_raw.get("name") or ""),
        "duration": int(duration or 0),
        "pic": str(pic or ""),
        "alias": list(raw.get("alias") or raw.get("alia") or []),
        "fee": raw.get("fee"),
        # 热度：搜索接口会给 0-100 的 pop，同名多版本时靠它认出原唱
        "pop": float(raw.get("pop") or 0),
        # 网易自己的原唱标记：1=原唱 2=翻唱 3=改编(含DJ/片段) 0/None=未标注
        "ocType": raw.get("originCoverType"),
    }


def artist_text(song: Dict[str, Any]) -> str:
    artists = song.get("artists") or song.get("ar") or []
    names = []
    for a in artists:
        # 不同接口给的形状不一样：字符串、{"name": ...} 都见过
        if isinstance(a, dict):
            name = a.get("name") or a.get("nickname") or ""
            if name:
                names.append(str(name))
        elif a:
            names.append(str(a))
    return "、".join(names) or "未知歌手"


def duration_text(ms: Any) -> str:
    try:
        total = int(int(ms) / 1000)
    except (TypeError, ValueError):
        return "--:--"
    return "{:d}:{:02d}".format(total // 60, total % 60)


_LRC_TAG = re.compile(r"\[(\d{1,3}):(\d{2}(?:[.:]\d{1,3})?)\]")


def parse_lrc(raw: str, *, keep_empty: bool = False) -> List[Tuple[float, str]]:
    """``[mm:ss.xxx]歌词`` -> ``[(秒, 歌词), ...]``，支持一行多个时间轴。"""
    timeline: List[Tuple[float, str]] = []
    for line in str(raw or "").splitlines():
        matches = list(_LRC_TAG.finditer(line))
        if not matches:
            continue
        text = re.sub(r"\[[^\]]*\]", "", line).strip()
        if not text and not keep_empty:
            continue
        for match in matches:
            try:
                seconds = int(match.group(1)) * 60 + float(
                    match.group(2).replace(":", ".")
                )
            except ValueError:
                continue
            timeline.append((seconds, text))
    timeline.sort(key=lambda item: item[0])
    return timeline


def lyric_window(
    timeline: List[Tuple[float, str]], elapsed: float, span: int = 6
) -> List[Dict[str, Any]]:
    """取出当前句及后续几句，附带是否当前句标记。"""
    if not timeline:
        return []
    times = [item[0] for item in timeline]
    import bisect

    index = max(0, bisect.bisect_right(times, max(0.0, elapsed)) - 1)
    window = []
    for offset, (seconds, text) in enumerate(
        timeline[index : index + span], start=index
    ):
        window.append(
            {"time": round(seconds, 2), "text": text, "current": offset == index}
        )
    return window


COVER_MARKERS = (
    "原唱",
    "翻唱",
    "cover",
    "女声版",
    "男声版",
    "童声版",
    "升调",
    "降调",
    "dj版",
    "remix",
    "伴奏",
    "纯音乐",
    "钢琴版",
    "吉他版",
    "口琴版",
    "铃声",
    "抖音",
    "热播",
    "高音质",
    "无损",
    "3d环绕",
    "8d环绕",
    "片段",
    "改编",
)


def artist_matches(song: Dict[str, Any], hint: str) -> bool:
    """歌手名是否对得上。除了整体包含，还认前三字——「宇多田光」和
    「宇多田ヒカル」这种中日文写法不同、但开头的名字是一样的。"""
    want = "".join(ch for ch in str(hint or "").lower() if ch.isalnum())
    if not want:
        return False
    for name in song.get("artists") or []:
        have = "".join(ch for ch in str(name).lower() if ch.isalnum())
        if want in have or (len(want) >= 3 and want[:3] in have):
            return True
    return False


def is_probable_cover(song: Dict[str, Any]) -> bool:
    """翻唱/伴奏/改编版的识别。

    搜索接口会把这些排在正版前面，而且名字里还写着「(原唱 周杰伦)」，
    最容易被误当成原版——所以名字里出现这些标记的直接判定为翻唱。
    """
    if song.get("ocType") == 2:
        return True
    name = str(song.get("name") or "").lower()
    # 「晴天 (原唱 周杰伦)」这种把别人名字写进标题的，一律按翻唱处理
    if re.search(r"[（(]\s*(原唱|翻自|cover)", name, flags=re.I):
        return True
    return any(marker in name for marker in COVER_MARKERS)


def rank_songs(
    songs: List[Dict[str, Any]], keyword: str = "", artist: str = ""
) -> List[Dict[str, Any]]:
    """按「是不是正版、歌手对不对、名字像不像」重排搜索结果。

    分数越高越靠前：
      +60 歌手命中（搜索词里点了名的那位）
      +40 歌名完全一致
      +15 歌名包含
      -50 判定为翻唱
      +5  有音源（拿得到 url）
    """

    def norm(value: Any) -> str:
        return "".join(ch for ch in str(value or "").lower() if ch.isalnum())

    key = norm(keyword)
    wanted = norm(artist)

    def score(song: Dict[str, Any]) -> int:
        s = 0
        name = norm(song.get("name"))
        artists = [norm(a) for a in (song.get("artists") or [])]
        if wanted and (any(wanted in a for a in artists) or artist_matches(song, artist)):
            s += 60
        if key and name == key:
            s += 40
        elif key and key in name:
            s += 15
        oc = song.get("ocType")
        if oc == 1:
            s += 40          # 网易标了「原唱」，比任何猜测都可信
        elif oc == 3:
            s -= 20          # 改编/DJ/片段
        if is_probable_cover(song):
            s -= 50
        if song.get("url"):
            s += 5
        try:
            s += int(float(song.get("pop") or 0) / 10)
        except (TypeError, ValueError):
            pass
        return s

    return sorted(songs, key=score, reverse=True)


def pick_song(
    songs: List[Dict[str, Any]], keyword: str, artist: str = ""
) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]]]:
    """在搜索结果里挑一个最像的。

    返回 ``(命中歌曲, 候选列表)``；命中为 ``None`` 时调用方应让用户从候选里选。
    """

    def norm(value: Any) -> str:
        return "".join(ch for ch in str(value or "").lower() if ch.isalnum())

    songs = [s for s in songs if s and s.get("id")]
    if not songs:
        return None, []
    songs = rank_songs(songs, keyword, artist)
    key = norm(keyword)
    wanted_artist = norm(artist)

    def title_hit(song: Dict[str, Any]) -> bool:
        name = norm(song.get("name"))
        if name == key:
            return True
        stripped = norm(
            re.sub(r"sped up|sped|live|翻唱|cover|伴奏|remix", "", song.get("name", ""), flags=re.I)
        )
        return stripped == key

    def artist_hit(song: Dict[str, Any]) -> bool:
        if not wanted_artist:
            return False
        return artist_matches(song, artist)

    # 点了歌手名的，就只认这位歌手唱的；宁可让用户选，也不塞翻唱
    matched = [s for s in songs if title_hit(s) and (not wanted_artist or artist_hit(s))]
    if not matched:
        matched = [s for s in songs if title_hit(s)]
    if not matched:
        # 歌名不完整（少了副标题之类）时退化为包含匹配
        matched = [s for s in songs if key and key in norm(s.get("name"))]
    if not matched:
        return None, songs[:5]

    exact = [s for s in matched if norm(s.get("name")) == key]
    pool = exact or matched
    # 翻唱一律不替用户做决定：宁可让人挑，也不能把某个翻唱当原版放出去
    # （踩过：「稻香」搜出来第一名是个 oc=2 的翻唱，被自动选中）。
    clean = [s for s in pool if not is_probable_cover(s)]
    if not clean:
        return None, pool[:5]
    pool = clean
    # 命中里只有一个被网易标成「原唱」的，就是它，别再让用户挑
    originals = [s for s in pool if s.get("ocType") == 1]
    if len(originals) == 1:
        return originals[0], pool[:5]
    if originals:
        artists = {norm(a) for s in originals for a in (s.get("artists") or [])}
        if len(artists) == 1:
            return originals[0], pool[:5]
    def trusted(s: Dict[str, Any]) -> bool:
        """没点名歌手时，只信网易标了「原唱」的；否则宁可让用户挑。

        踩过：「稻香」搜出来的第一名是别人自传的版本（歌名对、歌手叫 Jay），
        oc=0，长得跟真的似的——放出来就是「加歌加错了」。
        """
        if wanted_artist and artist_hit(s):
            return True
        return s.get("ocType") == 1

    if len(pool) == 1:
        return (pool[0] if trusted(pool[0]) else None), pool
    # 同名多版本（原唱 + 各种翻唱）：热度拉开差距就直接选最热的那个，
    # 差距不明显才让用户自己挑。pop 是搜索接口给的 0-100 热度值。
    if not wanted_artist:
        # 同一个版本会被接口返回多条（不同音质/版权），先按「歌名+歌手」去重，
        # 否则两条一模一样的原版会把热度差抹平，永远选不出来。
        seen: Dict[Any, Dict[str, Any]] = {}
        for s in pool:
            key = (
                norm(s.get("name")),
                tuple(sorted(norm(a) for a in (s.get("artists") or []))),
            )
            if key not in seen or float(s.get("pop") or 0) > float(seen[key].get("pop") or 0):
                seen[key] = s
        uniq = list(seen.values())
        by_pop = sorted(uniq, key=lambda s: float(s.get("pop") or 0), reverse=True)
        if len(by_pop) == 1:
            return (by_pop[0] if trusted(by_pop[0]) else None), by_pop
        if len(by_pop) >= 2:
            top = float(by_pop[0].get("pop") or 0)
            second = float(by_pop[1].get("pop") or 0)
            # 热度 90 以上、明显领先 10 分以上，且网易标了原唱，才敢替你选
            if top >= 90 and top - second >= 10 and by_pop[0].get("ocType") == 1:
                return by_pop[0], by_pop[:5]
    return None, pool[:5]


# --------------------------------------------------------------------------- #
# 客户端
# --------------------------------------------------------------------------- #
class NcmClient:
    def __init__(
        self,
        cookie: str = "",
        *,
        base: str = MUSIC_BASE,
        timeout: float = 12.0,
        user_agent: str = DEFAULT_UA,
        extra_cookie: str = DEFAULT_EXTRA_COOKIE,
        logger: Any = None,
        appver: str = "",
        versioncode: str = "",
        osver: str = "",
        proxy: str = "",
    ) -> None:
        self.base = (base or MUSIC_BASE).rstrip("/")
        self.timeout = max(3.0, float(timeout or 12.0))
        self.user_agent = user_agent or DEFAULT_UA
        self.extra_cookie = extra_cookie or ""
        self.logger = logger
        # eapi 里伪装成哪个版本的客户端（App 会校验房间里对方的版本）
        self.appver = (appver or "").strip() or eapi_crypto.DEFAULT_APPVER
        self.versioncode = (versioncode or "").strip() or eapi_crypto.DEFAULT_VERSIONCODE
        self.osver = (osver or "").strip() or eapi_crypto.DEFAULT_OSVER
        # 落地机/VPS 常见需求：走本地代理出去（http://127.0.0.1:7890）
        self.proxy = (proxy or "").strip()
        self._cookie = ""
        self._session: Optional[aiohttp.ClientSession] = None
        self._session_lock = asyncio.Lock()
        self._nick_cache: Dict[str, str] = {}
        self.set_cookie(cookie)

    # -- Cookie / 会话 ---------------------------------------------------- #
    def set_cookie(self, cookie: str) -> None:
        self._cookie = (cookie or "").strip().strip(";").strip()

    @property
    def cookie(self) -> str:
        raw = self._cookie.strip().strip(";").strip()
        if not raw or not self.extra_cookie:
            return raw
        keys = {
            part.split("=", 1)[0].strip()
            for part in raw.split(";")
            if "=" in part
        }
        extra = [
            part.strip()
            for part in self.extra_cookie.split(";")
            if part.strip() and part.split("=", 1)[0].strip() not in keys
        ]
        return raw + ("; " + "; ".join(extra) if extra else "")

    @property
    def csrf(self) -> str:
        return cookie_value(self._cookie, "__csrf")

    @property
    def logged_in(self) -> bool:
        return bool(cookie_value(self._cookie, "MUSIC_U"))

    def _absorb_set_cookies(self, set_cookie_headers: List[str]) -> None:
        jar: Dict[str, str] = {}
        for line in set_cookie_headers or []:
            first = line.split(";", 1)[0]
            if "=" not in first:
                continue
            key, value = first.split("=", 1)
            key, value = key.strip(), value.strip().strip('"')
            if key and value:
                jar[key] = value
        if not jar:
            return
        current: Dict[str, str] = {}
        for part in self._cookie.split(";"):
            if "=" in part:
                key, value = part.split("=", 1)
                current[key.strip()] = value.strip()
        current.update(jar)
        self._cookie = "; ".join("{}={}".format(k, v) for k, v in current.items() if v)

    async def _get_session(self) -> aiohttp.ClientSession:
        async with self._session_lock:
            if self._session is None or self._session.closed:
                self._session = aiohttp.ClientSession(
                    timeout=aiohttp.ClientTimeout(total=self.timeout)
                )
            return self._session

    def reset_session(self) -> None:
        """丢掉复用的 aiohttp 会话。

        扫码登录成功后必须调一次：旧会话里带着登录前的 Cookie，
        继续用它会出现「服务端说登录成功、下一次请求还是未登录」。
        """
        session = self._session
        self._session = None
        if session is not None and not session.closed:
            try:
                asyncio.get_event_loop().create_task(session.close())
            except Exception:
                pass

    async def close(self) -> None:
        session = self._session
        self._session = None
        if session is not None and not session.closed:
            try:
                await session.close()
            except Exception:  # pragma: no cover - 关闭失败不影响业务
                pass

    def _headers(self, referer: str = "", content_type: str = "") -> Dict[str, str]:
        headers = {
            "User-Agent": self.user_agent,
            "Referer": referer or (self.base + "/"),
            "Accept": "*/*",
            "Accept-Language": "zh-CN,zh;q=0.9",
        }
        cookie = self.cookie
        if cookie:
            headers["Cookie"] = cookie
        if content_type:
            headers["Content-Type"] = content_type
        return headers

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        form: Optional[Dict[str, Any]] = None,
        raw_body: Optional[str] = None,
        json_body: Any = None,
        referer: str = "",
        allow_redirects: bool = True,
        headers: Optional[Dict[str, str]] = None,
    ) -> Tuple[int, Any, str, List[str]]:
        url = path if path.startswith("http") else (self.base + path)
        session = await self._get_session()
        data: Any = None
        content_type = ""
        if raw_body is not None:
            data = raw_body.encode("utf-8")
            content_type = "application/x-www-form-urlencoded"
        elif json_body is not None:
            data = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
            content_type = "application/json"
        elif form is not None:
            data = {
                str(k): ("" if v is None else str(v)) for k, v in form.items()
            }
            content_type = "application/x-www-form-urlencoded"

        try:
            async with session.request(
                method,
                url,
                params=params,
                data=data,
                headers=headers or self._headers(referer, content_type),
                allow_redirects=allow_redirects,
                **({"proxy": self.proxy} if self.proxy else {}),
            ) as resp:
                status = resp.status
                raw = await resp.read()
                try:
                    cookies = list(resp.headers.getall("Set-Cookie", []))
                except Exception:
                    cookies = []
        except asyncio.TimeoutError as exc:
            raise NcmError("请求网易云超时（{}s）".format(self.timeout)) from exc
        except aiohttp.ClientError as exc:
            raise NcmError("网络错误：{}".format(exc)) from exc

        self._absorb_set_cookies(cookies)
        text = raw.decode("utf-8", "ignore")
        payload: Any = None
        if text:
            try:
                payload = json.loads(text)
            except ValueError:
                payload = None
        return status, payload, text, cookies

    async def _api_get(
        self, path: str, params: Optional[Dict[str, Any]] = None, **kwargs: Any
    ) -> Dict[str, Any]:
        status, payload, text, _ = await self._request(
            "GET", path, params=params, **kwargs
        )
        _check_http(status, path)
        if not isinstance(payload, dict):
            raise NcmError(
                "接口 {} 返回非 JSON（HTTP {}）：{}".format(
                    path, status, (text or "")[:120]
                )
            )
        return payload

    async def _api_post(
        self,
        path: str,
        form: Optional[Dict[str, Any]] = None,
        *,
        with_csrf: bool = True,
        params: Optional[Dict[str, Any]] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        form = dict(form or {})
        params = dict(params or {})
        if with_csrf:
            csrf = self.csrf
            form.setdefault("csrf_token", csrf)
            params.setdefault("csrf_token", csrf)
        status, payload, text, _ = await self._request(
            "POST", path, params=params or None, form=form, **kwargs
        )
        _check_http(status, path)
        if not isinstance(payload, dict):
            raise NcmError(
                "接口 {} 返回非 JSON（HTTP {}）：{}".format(
                    path, status, (text or "")[:120]
                )
            )
        return payload

    def _require_login(self, action: str) -> None:
        if not self.logged_in:
            raise NcmAuthRequired(
                "{} 需要登录：先发「/ncm cookie MUSIC_U=...; __csrf=...」"
                "或「/ncm 登录 手机号 密码」。".format(action)
            )

    # -- eapi 加密通道 ----------------------------------------------------- #
    # 房主模式（自己建房）的所有房间接口都必须走这里；明文 /api 通道只能当被邀请方。
    async def eapi(self, path: str, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        api_path = "/api/" + str(path).lstrip("/")
        jar = cookie_jar(self.cookie)
        jar.setdefault("os", "ios")
        if jar.get("os") in ("pc", "android"):
            # 版本校验按 iOS 客户端走：App Store 上的版本号最好查、最不容易过期
            jar["os"] = "ios"
        jar["appver"] = self.appver
        jar["versioncode"] = self.versioncode
        jar["osver"] = self.osver
        if not jar.get("deviceId"):
            jar["deviceId"] = "astrbot-" + md5_hex(
                jar.get("MUSIC_U") or "anon"
            )[:12]

        body: Dict[str, Any] = dict(payload or {})
        body.setdefault("e_r", True)
        body["header"] = eapi_crypto.default_header(jar)
        params = eapi_crypto.build_params(api_path, body)

        session = await self._get_session()
        headers = {
            "User-Agent": eapi_crypto.client_ua(self.appver, self.versioncode, self.osver),
            "Referer": "https://music.163.com/",
            "Content-Type": "application/x-www-form-urlencoded",
            "Cookie": cookie_string(jar),
        }
        url = eapi_crypto.EAPI_HOST + "/eapi" + api_path[len("/api") :]
        try:
            async with session.post(
                url, data={"params": params}, headers=headers, allow_redirects=True
            ) as resp:
                status = resp.status
                raw = await resp.read()
                try:
                    cookies = list(resp.headers.getall("Set-Cookie", []))
                except Exception:
                    cookies = []
        except asyncio.TimeoutError as exc:
            raise NcmError("eapi 请求超时（{}s）".format(self.timeout)) from exc
        except aiohttp.ClientError as exc:
            raise NcmError("eapi 网络错误：{}".format(exc)) from exc

        self._absorb_set_cookies(cookies)
        _check_http(status, api_path)
        text = eapi_crypto.decrypt_response(raw)
        if not text.strip():
            raise NcmError(
                "eapi {} 返回空响应（HTTP {}），可能是加密参数被拒".format(
                    api_path, status
                )
            )
        try:
            data = json.loads(text)
        except ValueError:
            raise NcmError(
                "eapi {} 返回的不是 JSON（HTTP {}）：{}".format(
                    api_path, status, text[:120]
                )
            )
        if not isinstance(data, dict):
            raise NcmError("eapi {} 返回结构异常".format(api_path))
        _check_result(data, api_path)
        return data

    # -- 账号 ------------------------------------------------------------- #
    async def account(self) -> Dict[str, Any]:
        data = await self._api_get("/api/nuser/account/get")
        if str(data.get("code")) == "301":
            return {"loggedIn": False, "userId": "", "raw": data}
        _check_result(data, "查询账号")
        profile = data.get("profile")
        if profile is None and "profile" in data and not data.get("account"):
            return {"loggedIn": False, "userId": "", "raw": data}
        if not isinstance(profile, dict) or not profile.get("userId"):
            raise NcmError("账号资料暂不完整，请稍后重试。")
        return {
            "loggedIn": bool(profile.get("userId")),
            "userId": str(profile.get("userId") or ""),
            "nickname": profile.get("nickname") or "",
            "avatar": profile.get("avatarUrl") or "",
            "vipType": profile.get("vipType"),
            "raw": data,
        }

    async def login_cellphone(
        self, phone: str, password: str, countrycode: str = "86"
    ) -> Dict[str, Any]:
        """手机号 + 密码登录（密码 md5 后直传，等价网页端）。"""
        phone = str(phone or "").strip()
        if not phone or not password:
            raise NcmError("手机号和密码都要填。")
        data = await self._api_post(
            "/api/login/cellphone",
            {
                "phone": phone,
                "password": md5_hex(password),
                "countrycode": str(countrycode or "86"),
                "rememberLogin": "true",
            },
            with_csrf=bool(self.csrf),
        )
        code = data.get("code")
        if code != 200:
            message = data.get("message") or data.get("msg") or "未知错误"
            raise NcmError("登录失败（code={}）：{}".format(code, message))
        if not self.logged_in:
            raise NcmError("登录返回成功但没有拿到 MUSIC_U，请改用 Cookie 方式。")
        # 登录成功后补一次 csrf（部分账号响应不带 __csrf）
        if not self.csrf:
            try:
                await self._api_get("/api/nuser/account/get")
            except NcmError:
                pass
        return data

    async def qrcode_create(self) -> Dict[str, str]:
        data = await self._api_post(
            "/api/login/qrcode/unikey", {"type": "1"}, with_csrf=False
        )
        key = str(data.get("unikey") or "")
        if not key:
            raise NcmError("拿不到二维码 key：{}".format(data))
        return {
            "key": key,
            "url": "https://music.163.com/login?codekey=" + key,
        }

    async def qrcode_check(self, key: str) -> Dict[str, Any]:
        """返回 ``{"code": 800|801|802|803, "message": ...}``，803 表示登录成功。"""
        data = await self._api_post(
            "/api/login/qrcode/client/login",
            {"key": key, "type": "1"},
            with_csrf=False,
        )
        code = data.get("code")
        messages = {
            800: "二维码已过期，请重新获取",
            801: "等待扫码",
            802: "已扫码，等待手机确认",
            803: "登录成功",
        }
        return {
            "code": code,
            "message": messages.get(code) or data.get("message") or str(data),
            "nickname": (data.get("nickname") or ""),
            "loggedIn": self.logged_in,
        }

    # -- 搜索 / 详情 / 歌词 ----------------------------------------------- #
    async def search_songs(
        self, keyword: str, limit: int = 10, offset: int = 0
    ) -> List[Dict[str, Any]]:
        keyword = (keyword or "").strip()
        if not keyword:
            return []
        limit = max(1, min(int(limit or 10), 50))
        errors: List[str] = []

        # 1) cloudsearch：唯一带 pop（0-100 热度）的接口。
        #    同名多版本时靠它认出原唱——网页接口拿不到热度，会让人在一堆翻唱里挑。
        try:
            data = await self._api_post(
                "/api/cloudsearch/pc",
                {"s": keyword, "type": "1", "limit": str(limit), "offset": str(offset)},
                with_csrf=bool(self.csrf),
            )
            songs = ((data.get("result") or {}).get("songs") or [])
            normalized = [normalize_song(s) for s in songs]
            normalized = [s for s in normalized if s]
            if normalized:
                return normalized
        except NcmError as exc:
            errors.append(str(exc))

        # 2) 网页搜索接口，最稳
        try:
            data = await self._api_get(
                "/api/search/get/web",
                {"s": keyword, "type": 1, "limit": limit, "offset": offset},
            )
            songs = ((data.get("result") or {}).get("songs") or [])
            normalized = [normalize_song(s) for s in songs]
            normalized = [s for s in normalized if s]
            if normalized:
                return normalized
        except NcmError as exc:
            errors.append(str(exc))

        # 2) 老 POST 接口
        try:
            data = await self._api_post(
                "/api/search/get",
                {"s": keyword, "type": "1", "limit": str(limit), "offset": str(offset)},
                with_csrf=bool(self.csrf),
            )
            songs = ((data.get("result") or {}).get("songs") or [])
            normalized = [normalize_song(s) for s in songs]
            normalized = [s for s in normalized if s]
            if normalized:
                return normalized
        except NcmError as exc:
            errors.append(str(exc))

        # 3) cloudsearch
        try:
            data = await self._api_post(
                "/api/cloudsearch/pc",
                {"s": keyword, "type": "1", "limit": str(limit), "offset": str(offset)},
                with_csrf=bool(self.csrf),
            )
            songs = ((data.get("result") or {}).get("songs") or [])
            normalized = [normalize_song(s) for s in songs]
            normalized = [s for s in normalized if s]
            if normalized:
                return normalized
        except NcmError as exc:
            errors.append(str(exc))

        if errors:
            raise NcmError("搜索失败：" + " / ".join(errors[-2:]))
        return []

    async def song_detail(self, song_ids: List[str]) -> List[Dict[str, Any]]:
        ids = [str(i).strip() for i in (song_ids or []) if str(i).strip().isdigit()]
        if not ids:
            return []
        ids = ids[:50]
        # v3 带 picUrl / fee，优先
        try:
            data = await self._api_post(
                "/api/v3/song/detail",
                {"c": json.dumps([{"id": int(i)} for i in ids], separators=(",", ":"))},
                with_csrf=bool(self.csrf),
            )
            songs = [normalize_song(s) for s in (data.get("songs") or [])]
            songs = [s for s in songs if s]
            if songs:
                return songs
        except NcmError:
            pass
        data = await self._api_get(
            "/api/song/detail", {"ids": json.dumps([int(i) for i in ids])}
        )
        songs = [normalize_song(s) for s in (data.get("songs") or [])]
        return [s for s in songs if s]

    async def song_info(self, song_id: str) -> Optional[Dict[str, Any]]:
        songs = await self.song_detail([str(song_id)])
        return songs[0] if songs else None

    async def lyric(self, song_id: str) -> Dict[str, Any]:
        data = await self._api_get(
            "/api/song/lyric",
            {"id": str(song_id), "lv": 1, "kv": 1, "tv": -1},
        )
        return {
            "songId": str(song_id),
            "lyric": (data.get("lrc") or {}).get("lyric", ""),
            "translated": (data.get("tlyric") or {}).get("lyric", ""),
            "romanized": (data.get("romalrc") or {}).get("lyric", ""),
        }

    async def song_url(self, song_id: str, br: int = 320000) -> str:
        """拿播放直链；无版权/VIP 会返回空串。"""
        data = await self._api_get(
            "/api/song/enhance/player/url",
            {"ids": "[{}]".format(int(song_id)), "br": br},
        )
        items = data.get("data") or []
        if items and isinstance(items[0], dict):
            return str(items[0].get("url") or "")
        return ""

    # -- 评论 / 私信 ------------------------------------------------------- #
    async def comments(
        self, song_id: str, limit: int = 20, offset: int = 0
    ) -> Dict[str, Any]:
        limit = max(1, min(int(limit or 20), 50))
        offset = max(0, int(offset or 0))
        data = await self._api_get(
            "/api/v1/resource/comments/R_SO_4_" + str(song_id),
            {"limit": limit, "offset": offset, "beforeTime": 0},
        )
        if data.get("code") not in (None, 200):
            raise NcmError(
                "读取评论失败（code={}）：{}".format(
                    data.get("code"), data.get("message") or data.get("msg") or ""
                )
            )

        def pack(item: Dict[str, Any]) -> Dict[str, Any]:
            user = item.get("user") or {}
            return {
                "id": item.get("commentId"),
                "userId": user.get("userId"),
                "nickname": user.get("nickname") or "匿名",
                "content": (item.get("content") or "").replace("\n", " "),
                "liked": item.get("likedCount") or 0,
                "time": item.get("time"),
                "replies": [
                    {
                        "nickname": ((r.get("user") or {}).get("nickname") or ""),
                        "content": (r.get("content") or "").replace("\n", " "),
                    }
                    for r in (item.get("beReplied") or [])
                ],
            }

        return {
            "songId": str(song_id),
            "total": data.get("total") or 0,
            "more": bool(data.get("more")),
            "hot": [pack(c) for c in (data.get("hotComments") or [])],
            "items": [pack(c) for c in (data.get("comments") or [])],
        }

    async def post_comment(self, song_id: str, content: str) -> Dict[str, Any]:
        self._require_login("发评论")
        content = (content or "").strip()
        if not content:
            raise NcmError("评论内容不能为空。")
        if len(content) > 140:
            raise NcmError("网易云评论最多 140 字，当前 {} 字。".format(len(content)))
        data = await self._api_post(
            "/api/v1/resource/comments/add",
            {"threadId": "R_SO_4_" + str(song_id), "content": content},
        )
        if data.get("code") != 200:
            raise NcmError(
                "评论失败（code={}）：{}".format(
                    data.get("code"), data.get("message") or data.get("msg") or ""
                )
            )
        comment = data.get("comment") or {}
        return {
            "commentId": comment.get("commentId"),
            "content": comment.get("content") or content,
        }

    async def private_threads(self, limit: int = 20) -> List[Dict[str, Any]]:
        """私信会话列表：谁给我发过消息、还有几条没读。"""
        self._require_login("查看私信")
        data = await self.eapi("msg/private/users", {"limit": int(limit)})
        return data.get("msgs") or data.get("data") or []

    async def private_history(self, user_id: str, limit: int = 20) -> List[Dict[str, Any]]:
        """跟某个人的私信记录。一起听的邀请卡和「我们一起听了 X 分钟」都在这里。"""
        self._require_login("查看私信")
        data = await self.eapi(
            "msg/private/history", {"userId": int(user_id), "limit": int(limit)}
        )
        return data.get("msgs") or []

    async def together_records(self, user_id: str, limit: int = 50) -> List[Dict[str, Any]]:
        """从私信里拣出「我们一起听了 X 分钟」这类结束记录，当一起听历史用。"""
        msgs = await self.private_history(user_id, limit=limit)
        records: List[Dict[str, Any]] = []
        for msg in msgs:
            content = _msg_content(msg)
            body = content.get("bizAdaptiveBody") or {}
            if not body or content.get("bizChannel") != "music_listen_together":
                continue
            link = str(body.get("recordOrpheus") or "")
            room = ""
            m = re.search(r"roomId=([A-Za-z0-9_\-]+)", link)
            if m:
                room = m.group(1)
            minutes = 0
            m2 = re.search(r"(\d+)", str(body.get("timeTitle") or ""))
            if m2:
                minutes = int(m2.group(1))
            records.append(
                {
                    "roomId": room,
                    "minutes": minutes,
                    "title": body.get("title") or "",
                    "time": msg.get("time"),
                    "link": link,
                }
            )
        return records

    async def send_private_message(self, user_id: str, content: str) -> Dict[str, Any]:
        self._require_login("发私信")
        content = (content or "").strip()
        if not content:
            raise NcmError("私信内容不能为空。")
        data = await self._api_post(
            "/api/msg/private/send",
            {
                "userIds": json.dumps([int(user_id)], separators=(",", ":")),
                "msg": content,
                "type": "text",
            },
        )
        if data.get("code") != 200:
            raise NcmError(
                "私信失败（code={}）：{}".format(
                    data.get("code"), data.get("message") or data.get("msg") or ""
                )
            )
        return {"userId": str(user_id), "content": content}

    # -- 歌单 / 推荐 / 历史 ------------------------------------------------ #
    async def user_nickname(self, user_id: str) -> str:
        """取昵称。房间成员表里拿不到昵称时用它兜底，避免界面出现裸 ID。"""
        uid = str(user_id or "").strip()
        if not uid:
            return ""
        cached = self._nick_cache.get(uid)
        if cached:
            return cached
        data = await self._api_get("/api/v1/user/detail/{}".format(uid))
        profile = data.get("profile") or {}
        nick = str(profile.get("nickname") or "")
        if nick:
            self._nick_cache[uid] = nick
        return nick

    async def user_playlists(self, limit: int = 50) -> List[Dict[str, Any]]:
        self._require_login("读取歌单")
        account = await self.account()
        uid = account.get("userId")
        if not uid:
            raise NcmError("Cookie 已失效，取不到用户 ID。")
        data = await self._api_get(
            "/api/user/playlist", {"uid": uid, "limit": limit, "offset": 0}
        )
        playlists = []
        for pl in data.get("playlist") or []:
            playlists.append(
                {
                    "id": str(pl.get("id") or ""),
                    "name": pl.get("name") or "",
                    "count": pl.get("trackCount") or 0,
                    "mine": str((pl.get("creator") or {}).get("userId") or "") == str(uid),
                }
            )
        return playlists

    # ------------------------------------------------------------------ #
    # 发现 / 榜单 / 热搜（纯读）
    # ------------------------------------------------------------------ #
    async def hot_search(self, limit: int = 20) -> List[Dict[str, Any]]:
        """网易云热搜榜。旧接口 /api/search/hot/detail 早已 404，只能用这个。"""
        data = await self._api_get("/api/hotsearchlist/get")
        rows = data.get("data") or data.get("result") or []
        out = []
        for item in rows[: max(1, int(limit or 20))]:
            word = str(item.get("searchWord") or item.get("word") or "").strip()
            if not word:
                continue
            out.append(
                {
                    "word": word,
                    "score": item.get("score") or item.get("heat") or 0,
                    "note": str(item.get("content") or "")[:80],
                }
            )
        return out

    async def toplists(self) -> List[Dict[str, Any]]:
        data = await self._api_get("/api/toplist")
        rows = data.get("list") or []
        out = []
        for item in rows:
            out.append(
                {
                    "id": str(item.get("id") or ""),
                    "name": item.get("name") or "",
                    "freq": item.get("updateFrequency") or "",
                    "count": item.get("trackCount") or 0,
                }
            )
        return out

    async def toplist_songs(self, playlist_id: str, limit: int = 20):
        data = await self._api_get(
            "/api/playlist/track/all",
            {"id": str(playlist_id), "limit": int(limit or 20), "offset": 0},
        )
        songs = [normalize_song(t) for t in (data.get("songs") or [])]
        songs = [s for s in songs if s]
        if not songs:
            detail = await self.playlist_detail(playlist_id)
            songs = detail.get("songs") or []
        return songs[: int(limit or 20)]

    # ------------------------------------------------------------------ #
    # 写操作：资料 / 歌单
    # ------------------------------------------------------------------ #
    async def my_profile(self) -> Dict[str, Any]:
        account = await self.account()
        uid = str(account.get("userId") or "")
        if not uid:
            raise NcmAuthRequired("没有登录态，读不到资料。")
        data = await self._api_get("/api/v1/user/detail/{}".format(uid))
        profile = data.get("profile") or {}
        return {
            "uid": uid,
            "nickname": profile.get("nickname") or "",
            "signature": profile.get("signature") or "",
            "avatar": profile.get("avatarUrl") or "",
            "follows": profile.get("follows") or 0,
            "followeds": profile.get("followeds") or 0,
            "playlistCount": profile.get("playlistCount") or 0,
        }

    async def update_profile(
        self, nickname: str = "", signature: str = ""
    ) -> Dict[str, Any]:
        """改昵称 / 签名。字段为空表示不改那一项。"""
        self._require_login("修改资料")
        payload: Dict[str, Any] = {}
        if nickname.strip():
            payload["nickname"] = nickname.strip()
        if signature.strip():
            payload["signature"] = signature.strip()
        if not payload:
            raise NcmError("没给要改的内容。")
        data = await self._api_post(
            "/api/user/profile/update", payload, with_csrf=True
        )
        if str(data.get("code")) not in ("200", "0"):
            raise NcmError(
                "服务端拒绝：{}（{}）".format(
                    data.get("message") or data.get("msg") or "未知", data.get("code")
                )
            )
        return await self.my_profile()

    async def playlist_create(self, name: str, private: bool = False):
        self._require_login("建歌单")
        title = (name or "").strip()
        if not title:
            raise NcmError("歌单名不能为空。")
        data = await self._api_post(
            "/api/playlist/create",
            {"name": title, "privacy": "10" if private else "0"},
            with_csrf=True,
        )
        if str(data.get("code")) not in ("200", "0"):
            raise NcmError(data.get("message") or "建歌单失败。")
        pl = data.get("playlist") or {}
        return {
            "id": str(data.get("id") or pl.get("id") or ""),
            "name": title,
            "private": bool(private),
        }

    async def playlist_add_songs(self, playlist_id: str, song_ids) -> Dict[str, Any]:
        self._require_login("往歌单加歌")
        ids = [int(i) for i in song_ids if str(i).strip().isdigit()]
        if not ids:
            raise NcmError("没有有效的歌曲 ID。")
        data = await self._api_post(
            "/api/playlist/manipulate/tracks",
            {
                "op": "add",
                "pid": str(playlist_id),
                "trackIds": json.dumps(ids, separators=(",", ":")),
                "imme": "true",
            },
            with_csrf=True,
        )
        code = str(data.get("code"))
        if code not in ("200", "0"):
            raise NcmError(
                "加歌失败：{}（{}）".format(
                    data.get("message") or data.get("msg") or "可能超出歌单上限", code
                )
            )
        return {"playlistId": str(playlist_id), "added": len(ids)}

    async def playlist_remove_songs(
        self, playlist_id: str, song_ids
    ) -> Dict[str, Any]:
        self._require_login("从歌单删歌")
        ids = [int(i) for i in song_ids if str(i).strip().isdigit()]
        if not ids:
            raise NcmError("没有有效的歌曲 ID。")
        data = await self._api_post(
            "/api/playlist/manipulate/tracks",
            {
                "op": "del",
                "pid": str(playlist_id),
                "trackIds": json.dumps(ids, separators=(",", ":")),
            },
            with_csrf=True,
        )
        if str(data.get("code")) not in ("200", "0"):
            raise NcmError(data.get("message") or "删歌失败。")
        return {"playlistId": str(playlist_id), "removed": len(ids)}

    async def playlist_delete(self, playlist_id: str) -> bool:
        self._require_login("删歌单")
        # ids 必须是「JSON 数组的字符串」，直接传 "123" 会被当成非法参数静默失败
        data = await self._api_post(
            "/api/playlist/remove",
            {"ids": json.dumps([int(str(playlist_id).strip())])},
            with_csrf=True,
        )
        return str(data.get("code")) in ("200", "0")

    async def playlist_detail(self, playlist_id: str) -> Dict[str, Any]:
        data = await self._api_get(
            "/api/v6/playlist/detail", {"id": str(playlist_id)}
        )
        playlist = data.get("playlist") or {}
        songs = [normalize_song(t) for t in (playlist.get("tracks") or [])]
        songs = [s for s in songs if s]
        if not songs:
            ids = [
                str((t or {}).get("id"))
                for t in (playlist.get("trackIds") or [])[:50]
                if (t or {}).get("id")
            ]
            if ids:
                songs = await self.song_detail(ids)
        return {
            "id": str(playlist.get("id") or playlist_id),
            "name": playlist.get("name") or "",
            "count": playlist.get("trackCount") or len(songs),
            "songs": songs,
        }

    async def play_history(self, all_time: bool = False, limit: int = 30) -> List[Dict[str, Any]]:
        self._require_login("读取听歌排行")
        account = await self.account()
        uid = account.get("userId")
        if not uid:
            raise NcmError("Cookie 已失效，取不到用户 ID。")
        data = await self._api_get(
            "/api/v1/play/record",
            {"uid": uid, "type": "0" if all_time else "1", "limit": str(limit)},
        )
        records = data.get("allData") if all_time else data.get("weekData")
        result = []
        for item in records or []:
            song = normalize_song(item.get("song") or {})
            if not song:
                continue
            song["playCount"] = item.get("playCount") or item.get("score") or 0
            result.append(song)
        return result[:limit]

    async def daily_recommend(self) -> List[Dict[str, Any]]:
        self._require_login("读取每日推荐")
        # 注意：这个接口对 body 形式敏感，保持网页端一致的 "{}" 裸表单体
        status, payload, text, _ = await self._request(
            "POST",
            "/api/v3/discovery/recommend/songs",
            params={"csrf_token": self.csrf} if self.csrf else None,
            raw_body="{}",
        )
        if not isinstance(payload, dict):
            raise NcmError(
                "每日推荐返回非 JSON（HTTP {}）：{}".format(status, (text or "")[:120])
            )
        songs = ((payload.get("data") or {}).get("dailySongs") or [])
        result = []
        for item in songs:
            song = normalize_song(item)
            if not song:
                continue
            song["reason"] = item.get("reason") or ""
            result.append(song)
        return result

    async def like_song(self, song_id: str, like: bool = True) -> Dict[str, Any]:
        self._require_login("收藏歌曲")
        data = await self._api_get(
            "/api/radio/like",
            {
                "alg": "itembased",
                "trackId": str(song_id),
                "like": "true" if like else "false",
                "time": 25,
                "csrf_token": self.csrf,
            },
        )
        if data.get("code") != 200:
            raise NcmError(
                "{}失败（code={}）：{}".format(
                    "收藏" if like else "取消收藏",
                    data.get("code"),
                    data.get("message") or data.get("msg") or "",
                )
            )
        return {"songId": str(song_id), "liked": like}

    # -- 一起听 ------------------------------------------------------------ #
    async def room_im_login(self) -> Dict[str, str]:
        """取当前登录账号的云信临时凭据，不持久化、不跟随重定向。"""
        self._require_login("房间聊天")
        # 仅本次 IM 请求使用桌面客户端协议字段。保留原账号会话，不改动播放和登录通道。
        now = int(time.time() * 1000)
        fields = {
            "osver": "15.5", "os": "osx", "appver": "3.1.10.5100", "channel": "netease",
            "versioncode": "140", "buildver": str(now // 1000), "resolution": "1920x1080",
            "requestId": f"{now}_{secrets.randbelow(1000):04d}",
        }
        reserved = {k.lower() for k in fields}
        jar = {k: v for k, v in cookie_jar(self.cookie).items() if k.lower() not in reserved}
        headers = {
            "Accept": "application/json", "Accept-Language": "zh-CN,zh;q=0.9",
            "Cookie": cookie_string({**jar, **fields}),
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                          "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        }
        status, payload, _, _ = await self._request(
            "GET", "https://interface3.music.163.com/api/middle/im/token/get",
            params={"bizName": "music_listenTogether"}, allow_redirects=False, headers=headers,
        )
        _check_http(status, "房间聊天")
        if not isinstance(payload, dict):
            raise NcmError("聊天室登录响应异常。")
        _check_result(payload, "房间聊天")
        data = payload.get("data")
        if not isinstance(data, dict) or not data.get("accId") or not isinstance(
            data.get("token"), str
        ) or not data["token"].strip():
            raise NcmError("未获得聊天室登录信息。")
        return {"accId": str(data["accId"]), "token": data["token"]}

    async def together_status(self) -> Dict[str, Any]:
        """当前账号是否在房间里：``{"inRoom": bool, "roomInfo": {...}}``。"""
        self._require_login("一起听")
        data = await self._api_post("/api/listen/together/status/get", {})
        _check_result(data, "查询一起听房间")
        payload = data.get("data")
        active = payload.get("inRoom") if isinstance(payload, dict) else None
        info = payload.get("roomInfo") if isinstance(payload, dict) else None
        if info is None:
            info = {}
        if isinstance(payload, dict) and isinstance(info, dict):
            for field in ("roomId", "creatorId", "chatRoomId"):
                value = payload.get(field)
                if value and info.get(field) and str(info[field]) != str(value):
                    raise NcmError("房间身份信息不一致，保留原房间。")
                if value and not info.get(field):
                    info = {**info, field: value}
        if (
            not isinstance(active, (bool, int))
            or active not in (0, 1)
            or not isinstance(info, dict)
            or bool(active) != bool(info.get("roomId"))
        ):
            raise NcmError("房间状态暂不可用，保留原房间。")
        return {
            "inRoom": bool(active),
            "roomInfo": info,
            "raw": data,
        }

    async def together_accept(self, room_id: str, inviter_id: str) -> Dict[str, Any]:
        self._require_login("接受一起听邀请")
        data = await self._api_post(
            "/api/listen/together/play/invitation/accept",
            {"roomId": str(room_id), "inviterId": str(inviter_id)},
        )
        _check_result(data, "接受一起听邀请")
        payload = data.get("data")
        if (payload is False or data.get("result") is False
                or isinstance(payload, dict) and (payload.get("result") is False or payload.get("success") is False)):
            raise NcmError("服务端拒绝了这条邀请，请确认房间仍有效。")
        return data

    async def together_room_state(self, room_id: str) -> Dict[str, Any]:
        """房间快照：playCommand / playlist / roomInfo。"""
        self._require_login("读取一起听房间")
        data = await self._api_post(
            "/api/listen/together/sync/playlist/get", {"roomId": str(room_id)}
        )
        if data.get("code") != 200:
            raise NcmError(
                "读取房间失败（code={}）：{}（房间可能已结束）".format(
                    data.get("code"), data.get("message") or data.get("msg") or ""
                )
            )
        return data.get("data") or {}

    async def together_report_list(
        self, room_id: str, command: Dict[str, Any]
    ) -> Dict[str, Any]:
        self._require_login("同步一起听歌单")
        # 注意：歌单接口的载荷字段叫 playlistParam，播放接口才叫 commandInfo。
        # 用错名字会被网关直接判 400（空响应体），看起来像「接口被封」，实际只是参数名不对。
        data = await self._api_post(
            "/api/listen/together/sync/list/command/report",
            {
                "roomId": str(room_id),
                "playlistParam": json.dumps(
                    command, ensure_ascii=False, separators=(",", ":")
                ),
            },
        )
        if data.get("code") != 200 or not (data.get("data") or {}).get("result"):
            raise NcmError(
                "列表同步失败：{}".format(
                    json.dumps(data, ensure_ascii=False)[:200]
                )
            )
        return data

    async def together_report_play(
        self, room_id: str, command: Dict[str, Any]
    ) -> Dict[str, Any]:
        self._require_login("控制一起听播放")
        data = await self._api_post(
            "/api/listen/together/play/command/report",
            {
                "roomId": str(room_id),
                "commandInfo": json.dumps(
                    command, ensure_ascii=False, separators=(",", ":")
                ),
            },
        )
        if data.get("code") != 200 or not (data.get("data") or {}).get("result"):
            raise NcmError(
                "播放指令失败：{}".format(json.dumps(data, ensure_ascii=False)[:200])
            )
        return data

    async def together_end(self, room_id: str) -> Dict[str, Any]:
        self._require_login("退出一起听")
        data = await self._api_post(
            "/api/listen/together/end/v2",
            {"roomId": str(room_id), "shareInfo": "{}"},
        )
        return _check_exit(data)

    async def together_invite(self, room_id: str, acceptor_id: str) -> Dict[str, Any]:
        self._require_login("发送一起听邀请")
        data = await self._api_post(
            "/api/listen/together/invite/message/send",
            {"roomId": str(room_id), "acceptorId": str(acceptor_id)},
        )
        ok = data.get("code") == 200 and bool((data.get("data") or {}).get("result"))
        return {"success": ok, "raw": data}

    # -- 一起听 · 房主模式（eapi 通道）------------------------------------- #
    # 这一组接口让纯 HTTP 环境（Linux / Docker / VPS）也能自己建房并维持房间，
    # 不再依赖桌面客户端 CDP。
    async def host_room_create(self) -> Dict[str, Any]:
        """创建 host 模式房间。已在房间里时服务端返回 ALREADY_IN_ROOM + 现有房间。"""
        self._require_login("创建一起听房间")
        try:
            data = await self.eapi("listen/together/room/create", {})
        except NcmAuthRequired:
            raise
        except NcmError as exc:
            # eapi 建房偶发被拒时，退回明文档位（refer 是客户端埋点语义，缺了会被当异常来源）
            if "加密" in str(exc):
                raise
            data = await self._api_post(
                "/api/listen/together/room/create", {"refer": "songplay_more"}
            )
        _check_result(data, "创建一起听房间")
        payload = data.get("data") or data
        room = payload.get("roomInfo") or {}
        return {
            "room_id": str(room.get("roomId") or ""),
            "creator_id": str(room.get("creatorId") or ""),
            "chat_room_id": str(room.get("chatRoomId") or payload.get("chatRoomId") or ""),
            "type": str(payload.get("type") or ""),
            "already_in_room": str(payload.get("type") or "") == "ALREADY_IN_ROOM",
            "raw": data,
        }

    async def host_room_snapshot(self, room_id: str) -> Dict[str, Any]:
        """房主视角的房间快照：歌单版本、当前歌、进度。"""
        self._require_login("读取一起听房间")
        data = await self.eapi(
            "listen/together/sync/playlist/get", {"roomId": str(room_id)}
        )
        return data.get("data") or {}

    async def host_sync_list(
        self,
        room_id: str,
        user_id: str,
        song_ids: List[str],
        version: int,
        command_type: str = "REPLACE",
        play_mode: str = "",
    ) -> Dict[str, Any]:
        """改写房间歌单。version 用毫秒时间戳，服务端按大小判新旧。"""
        self._require_login("同步一起听歌单")
        playlist = {
            "commandType": command_type,
            "version": [{"userId": int(user_id or 0), "version": int(version)}],
            "anchorSongId": "",
            "anchorPosition": -1,
            "randomList": [str(x) for x in song_ids],
            "displayList": [str(x) for x in song_ids],
        }
        if play_mode:
            playlist["playMode"] = str(play_mode)
        return await self.eapi(
            "listen/together/sync/list/command/report",
            {
                "roomId": str(room_id),
                "playlistParam": json.dumps(
                    playlist, ensure_ascii=False, separators=(",", ":")
                ),
            },
        )

    async def host_play_command(
        self,
        room_id: str,
        *,
        command_type: str = "GOTO",
        progress: int = 0,
        former_song_id: str = "-1",
        target_song_id: str = "0",
        play_status: str = "PLAY",
    ) -> Dict[str, Any]:
        """切歌 / 播放 / 暂停。clientSeq 用毫秒时间戳。"""
        self._require_login("控制一起听播放")
        command = {
            "commandType": command_type,
            "progress": int(progress),
            "playStatus": play_status,
            "formerSongId": str(former_song_id),
            "targetSongId": str(target_song_id),
            "clientSeq": int(time.time() * 1000),
        }
        return await self.eapi(
            "listen/together/play/command/report",
            {
                "roomId": str(room_id),
                "commandInfo": json.dumps(
                    command, ensure_ascii=False, separators=(",", ":")
                ),
            },
        )

    async def host_heartbeat(
        self, room_id: str, song_id: Any, play_status: str, progress: int
    ) -> Dict[str, Any]:
        """房主心跳。停了这个房间就死了——这是纯 HTTP 建房能成立的关键。

        除了房间状态，还会带上客户端版本字段：对方 App 进房时会校验「房间里那一位的
        客户端版本」，不带就被判成低版本客户端，直接弹「需升级至最新版本」。多余字段
        服务端会忽略，所以这里把几种常见命名一次性都给上。
        """
        self._require_login("维持一起听房间")
        payload = {
            "roomId": str(room_id),
            "songId": int(song_id or 0),
            "playStatus": str(play_status or "PLAY"),
            "progress": max(0, int(progress)),
            # 版本信息（服务端按需读取，多的会被忽略）
            "clientVersion": self.appver,
            "appver": self.appver,
            "versioncode": self.versioncode,
            "os": "ios",
            "osver": self.osver,
            "deviceType": "iPhone",
        }
        reply = await self.eapi("listen/together/heartbeat", payload)
        # eapi 已检查外层 code。某些回执还会把拒绝放在 data 内。
        for part in (reply, reply.get("data")):
            if isinstance(part, dict):
                if "code" in part:
                    _check_result(part, "房主心跳")
                if part.get("result") is False or part.get("success") is False:
                    raise NcmError("服务端拒绝房主心跳。")
            elif part is False:
                raise NcmError("服务端拒绝房主心跳。")
        return reply

    async def host_room_end(self, room_id: str) -> Dict[str, Any]:
        self._require_login("结束一起听房间")
        try:
            data = await self.eapi(
                "listen/together/end/v2", {"roomId": str(room_id)}
            )
        except NcmAuthRequired:
            raise
        except NcmError:
            return await self.together_end(room_id)
        return _check_exit(data)
