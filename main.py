"""AstrBot 网易云音乐 / 一起听插件。

移植自 https://github.com/zbqbbm/netease-listen-together-mcp
（MCP 版走「桌面客户端 + CDP」；本插件按 AstrBot 的实际部署环境改成「纯 HTTP 一起听协议」，
CDP 只作为本机可选能力保留，用来建房 / 发原生邀请。）

指令入口
--------
- ``/ncm ...``    账号、搜索、歌词、评论、私信、歌单、推荐
- ``/一起听 ...``  加入房间、加歌、切歌、暂停、歌词定位、订阅播报、退出
- LLM tools       让大模型在对话里自己调（可在配置里关）

设计要点
--------
- 所有网络请求异步（aiohttp），不阻塞 AstrBot 事件循环。
- Cookie 支持三种来源：配置项 > KV（扫码/手机登录后写入）> 环境变量 ``NETEASE_COOKIE``。
- 一起听只走 HTTP，声音由房间里保持活跃的手机客户端播放；纯 HTTP 端不进声音链路。
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional, Tuple

_PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
if _PLUGIN_DIR not in sys.path:
    sys.path.insert(0, _PLUGIN_DIR)

from astrbot.api import AstrBotConfig, logger  # noqa: E402
from astrbot.api.event import AstrMessageEvent, filter  # noqa: E402
from astrbot.api.star import Context, Star  # noqa: E402

try:  # 组件在不同版本里的位置有小差异
    from astrbot.api.message_components import Image, Json, Plain
except Exception:  # pragma: no cover
    # 三个都要兜住：只兜 Plain 会让后面用到 Image/Json 的地方直接 NameError
    Image = None  # type: ignore
    Json = None  # type: ignore
    Plain = None  # type: ignore

_RAW_JSON_READY = False

try:
    import json as _json_mod
    from astrbot.api.message_components import Json as _JsonBase
    import astrbot.core.message.components as _mc_mod

    class TogetherCard(_mc_mod.Json):  # type: ignore[misc]
        """OneBot 的 json 段要求 data.data 是字符串，上游 Json.toDict() 给的是 dict。

        不改上游（改了会被插件升级覆盖，也会影响别的插件），只在自己的卡片上覆盖。
        """

        def toDict(self):  # noqa: N802 - 跟随上游命名
            return {
                "type": "json",
                "data": {"data": _json_mod.dumps(self.data, ensure_ascii=False)},
            }

    _RAW_JSON_READY = True
except Exception:  # pragma: no cover
    TogetherCard = None  # type: ignore

try:
    from astrbot.api.event import MessageChain
except Exception:  # pragma: no cover
    try:
        from astrbot.core.message.message_event_result import MessageChain  # type: ignore
    except Exception:
        MessageChain = None  # type: ignore

try:
    from .ncm_client import (  # noqa: F401
        NcmAuthRequired,
        NcmClient,
        NcmError,
        artist_text,
        duration_text,
        lyric_window,
        parse_lrc,
        pick_song,
        rank_songs,
        is_probable_cover,
        artist_matches,
    )
    from . import card_render
    from . import render
    from .together import TogetherEngine, TogetherError
    from .cdp_bridge import CdpBridge, CdpError
except ImportError:  # 兜底：插件目录被当作独立模块加载

    import card_render  # type: ignore
    import render  # type: ignore
    from ncm_client import (  # noqa: F401
        NcmAuthRequired,
        NcmClient,
        NcmError,
        artist_text,
        duration_text,
        lyric_window,
        parse_lrc,
        pick_song,
        rank_songs,
        is_probable_cover,
        artist_matches,
    )
    from together import TogetherEngine, TogetherError  # type: ignore
    from cdp_bridge import CdpBridge, CdpError  # type: ignore


PLUGIN_NAME = "astrbot_plugin_netease_together"

# 「切歌切到某首歌」的句子。AstrBot 的 RegexFilter 只做判断、不把捕获组
# 挂到 event 上，所以这里自己编译一份，处理器里再匹配一次拿歌名。
SWITCH_VERB = (
    "切歌切到|切歌到|切到|切换到|换成|换到|点歌|点一首|点首|来一首|来首|"
    "放一首|放|想听|要听|听"
)
LEAVE_PATTERN = re.compile(
    r"^[\s/!！。.、$]*(?:姜若璃|小璃|若璃|小姜)?[\s，,、:：]*(?:帮我|给我|替我)?[\s，,、:：]*"
    r"(?:(?:退出|离开|关掉|关一下|解散|退了)[\s]*(?:一起听|一起听房间|房间|这个房间)"
    r"|把(?:这个)?一起听(?:关|退|停)(?:了|掉|一下)?"
    r"|不听了|不听了一起|退出去)"
    r"[吧呀啊呗嘛了啦去~～。！!，,\s]*$"
)
SWITCH_PATTERN = re.compile(
    r"^[\s/!！。.、$]*(?:姜若璃|小璃|若璃|小姜)?[\s，,、:：]*"
    r"(?:帮我|给我|替我|帮忙)?[\s，,、:：]*"
    r"(?:" + SWITCH_VERB + r")"
    r"[\s，,、:：]*[《「“\"]?(?P<ncm_name>[^》」”\"\n]{2,40})[》」”\"]?$"
)

CONFIRM_PATTERN = re.compile(
    r"^[\s，,、。.!！~～]*(?:确认|确定|确认一下|就这样|改吧|建吧|加吧|执行|好|可以)[\s，,、。.!！~～]*$"
)

TOGETHER_ALIASES = {
    "join": {"加入", "进房", "接受", "join", "accept"},
    "status": {"状态", "status", "现在"},
    "room": {"房间", "列表", "歌单", "room", "list", "playlist"},
    "add": {"加", "加歌", "点歌", "add"},
    "goto": {"切", "切歌", "换", "换歌", "goto"},
    "pause": {"暂停", "pause", "停"},
    "resume": {"继续", "播放", "resume", "play"},
    "seek": {"快进", "进度", "seek", "跳"},
    "next": {"下", "下一首", "next"},
    "prev": {"上", "上一首", "prev", "previous"},
    "lyric": {"歌词", "词", "lyric", "唱到"},
    "watch": {"订阅", "监听", "watch", "关注"},
    "unwatch": {"退订", "取消订阅", "unwatch"},
    "leave": {"退出", "离开", "leave", "quit"},
    "card": {"卡片", "card", "邀请卡片", "发卡片"},
    "create": {"建房", "创建房间", "create", "开房"},
    "invite": {"邀请", "invite"},
    "diagnose": {"诊断", "检查", "自检", "diagnose", "doctor"},
    "link": {"链接", "分享", "link", "share"},
    "takeover": {"接管", "takeover", "认领"},
    "remove": {"删", "删除", "删歌", "移出", "remove", "del", "delete"},
    "clear": {"清空", "清空歌单", "clear"},
    "move": {"拖", "移动", "排序", "move"},
    "mode": {"模式", "播放模式", "随机", "顺序", "单曲", "mode", "random"},
    "like": {"红心", "喜欢", "收藏", "like"},
}

NCM_ALIASES = {
    "help": {"帮助", "help", "?", "？", "菜单", "说明"},
    "cookie": {"cookie", "ck", "设置cookie", "setcookie"},
    "login": {"登录", "login", "手机登录"},
    "qr": {"扫码", "二维码", "qr", "qrcode"},
    "logout": {"登出", "退出登录", "logout"},
    "status": {"状态", "status", "账号", "account"},
    "search": {"搜", "搜索", "search", "找"},
    "song": {"歌", "歌曲", "song", "详情"},
    "lyric": {"词", "歌词", "lyric"},
    "comments": {"评论", "comments", "热评"},
    "post_comment": {"评歌", "发评论", "写评论", "postcomment"},
    "playlists": {"歌单", "playlist", "playlists"},
    "recommend": {"推荐", "recommend", "每日推荐"},
    "history": {"排行", "历史", "history"},
    "like": {"喜欢", "like", "红心", "收藏"},
    "dm": {"私信", "dm", "message"},
    "audio": {"音频", "直链", "url", "audio"},
}


def _canon(table: Dict[str, set], token: str) -> Optional[str]:
    token = (token or "").strip().lower()
    for key, aliases in table.items():
        if token == key or token in aliases:
            return key
    return None


def _clock_text(seconds: Any) -> str:
    """秒 → m:ss，给注入上下文用（render 的实现在类里，这里要个独立小函数）。"""
    try:
        total = int(float(seconds or 0))
    except (TypeError, ValueError):
        total = 0
    return "{}:{:02d}".format(total // 60, total % 60)


# 「现在在放什么」这类问句，实测被当成搜歌关键词搜出五首不相关的歌。
_STATUS_ASK = re.compile(
    r"放什么|在放什么|放的什么|放啥|在放啥|听什么|在听什么|听的什么|听啥|在听啥|"
    r"什么歌|哪首|第几首|第几曲|播到哪|放到哪|进度|状态|谁在听|几个人|"
    r"现在听|现在放|正在听|正在放|在做什么|在干嘛|在干什么|咋样了|怎么样了"
)
_ADD_ASK = re.compile(r"^(加|点|搜|找|来|播|放歌|放首|播放|添加|收藏|下载|听一下|听听)")


def _looks_like_status_ask(text: str) -> bool:
    text = (text or "").strip()
    if not text:
        return False
    return bool(_STATUS_ASK.search(text))


def _looks_like_add_ask(text: str) -> bool:
    return bool(_ADD_ASK.search((text or "").strip()))


def parse_together_link(text: str) -> Optional[Tuple[str, str]]:
    """从一起听分享链接里抠出 (roomId, inviterId)。

    官方有两种链接：
      https://st.music.163.com/listen-together/share/?songId=1&roomId=R&inviterId=U
      https://st.music.163.com/listen-together/multishare/index.html?roomId=R&inviterUid=U&isFLT=false
    房间号本身带下划线（hex_时间戳），所以不能用纯数字正则。
    """
    text = text or ""
    if "roomId=" not in text and "roomid=" not in text.lower():
        return None
    room_match = re.search(r"roomId=([A-Za-z0-9_\-]{4,80})", text, re.IGNORECASE)
    if not room_match:
        return None
    room_id = room_match.group(1)
    inviter = re.search(r"inviter(?:Id|Uid|UID|id)=(\d{3,20})", text, re.IGNORECASE)
    if not inviter:
        # 有些链接只带邀请人 uid，换个字段名兜一下
        inviter = re.search(r"(?:uid|userId)=(\d{3,20})", text, re.IGNORECASE)
    inviter_id = inviter.group(1) if inviter else ""
    return room_id, inviter_id


class NeteaseTogetherPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig = None):
        super().__init__(context)
        self.cfg = config if config is not None else {}
        self.client = NcmClient(
            cookie=str(self._c("cookie", "") or ""),
            timeout=float(self._c("request_timeout", 12) or 12),
            logger=logger,
            proxy=str(self._c("http_proxy", "") or ""),
        )
        self.engine = TogetherEngine(
            self.client,
            logger=logger,
            heartbeat_interval=float(self._c("heartbeat_interval", 3) or 3),
            room_max_age=float(self._c("room_max_age", 1680) or 0),
            auto_advance=bool(self._c("host_auto_advance", False)),
        )
        self.engine.join_sync_progress = bool(self._c("join_sync_progress", True))
        self.cdp = CdpBridge(
            port=int(self._c("cdp_port", 9222) or 9222),
            node_path=str(self._c("node_path", "node") or "node"),
            client_path=str(self._c("client_path", "") or ""),
            logger=logger,
        )
        self._room_id: str = ""
        self._watch_task: Optional[asyncio.Task] = None

    # ------------------------------------------------------------------ #
    # 生命周期
    # ------------------------------------------------------------------ #
    async def initialize(self) -> None:
        # Cookie 优先级：扫码/登录写入的 KV 优先，其次配置项，最后环境变量。
        #
        # 之前是「配置项优先」，配置里躺着一份过期的 MUSIC_U：扫码登录明明成功、
        # KV 也写了新 Cookie，一重启又被配置里那条盖回去，于是永远「登录不上」。
        # 再加一个 cookie_source=cleared 的标记：主动登出之后，配置里那份也不许再捡回来。
        self._qr = None
        kv_cookie = str(await self._kv_get("cookie", "") or "").strip()
        cleared = bool(await self._kv_get("cookie_cleared", False))
        cookie = kv_cookie
        if not cookie and not cleared:
            cookie = str(self._c("cookie", "") or "").strip()
        if not cookie and not cleared:
            cookie = os.environ.get("NETEASE_COOKIE", "")
        if cookie:
            self.client.set_cookie(cookie)
        logger.info(
            "[netease] Cookie 来源={} 长度={}".format(
                "扫码/登录写入" if kv_cookie else ("已主动登出" if cleared else "配置项"),
                len(cookie),
            )
        )

        # 客户端版本伪装：官方 App 会校验房间里对方的版本，太老直接拒进
        try:
            self.client.appver = str(self._c("client_appver", "") or self.client.appver).strip()
            self.client.versioncode = str(
                self._c("client_versioncode", "") or self.client.versioncode
            ).strip()
            self.client.osver = str(self._c("client_osver", "") or self.client.osver).strip()
        except Exception:
            pass

        self._room_id = str(await self._kv_get("room_id", "") or "")
        if not self._room_id:
            self._room_id = str(self._c("default_room_id", "") or "")

        # 重启后把房主房间接回来：房间还在服务端活着，就得继续心跳，否则几秒后就失效。
        if self.client.logged_in:
            try:
                stored = await self._kv_get("host_room", {})
                if isinstance(stored, dict) and stored.get("roomId"):
                    if self.engine.restore_host(stored):
                        try:
                            await self.engine.host_attach(
                                stored["roomId"], stored.get("creatorId") or ""
                            )
                            # 房间号对得上不算数，得问服务端「我还在里面吗」，
                            # 否则会对着一个已经死掉的房间一直发心跳。
                            if not await self.engine.host_alive():
                                raise TogetherError("服务端说已经不在这个房间里了")
                            self._room_id = str(stored["roomId"])
                            logger.info(
                                "[netease] 已接管自建房间 {}，心跳恢复".format(
                                    stored["roomId"]
                                )
                            )
                        except Exception as exc:
                            logger.info(
                                "[netease] 旧自建房间不可用了（{}），已清理".format(exc)
                            )
                            self.engine._host = None
                            await self._kv_set("host_room", {})
            except Exception as exc:  # pragma: no cover - 启动阶段不阻塞
                logger.warning("[netease] 恢复房主房间失败: {}".format(exc))

        if self._c("auto_watch", False):
            self._watch_task = asyncio.create_task(self._watch_loop())
            logger.info(
                "[netease] 自动陪听已启动 interval={}s".format(
                    self._c("auto_watch_interval", 25)
                )
            )

        # 重启后恢复「房主最后一次真实在放什么」，否则只能看到我自己的命令
        try:
            saved = await self._kv_get("ncm_host_state", None)
            if saved:
                self.engine.import_state(saved)
                logger.info("[netease] 已恢复房主播放记录 room={}".format(
                    ",".join(self.engine.export_state().get("host_cmd", {}).keys()) or "-"
                ))
        except Exception:
            pass
        logger.info(
            "[netease] 插件已加载 cookie={} room={}".format(
                "yes" if self.client.logged_in else "no", self._room_id or "-"
            )
        )

    async def terminate(self) -> None:
        if self._watch_task:
            self._watch_task.cancel()
            self._watch_task = None
        try:
            await self.engine.stop_host_loop()
        except Exception:
            pass
        try:
            await self._kv_set("ncm_host_state", self.engine.export_state())
        except Exception:
            pass
        await self.client.close()

    # ------------------------------------------------------------------ #
    # 配置 / KV / 权限
    # ------------------------------------------------------------------ #
    def _c(self, key: str, default: Any = None) -> Any:
        try:
            value = self.cfg.get(key, default)
        except Exception:
            return default
        return default if value is None else value

    async def _kv_get(self, key: str, default: Any = None) -> Any:
        try:
            value = await self.get_kv_data(key, default)
        except Exception:
            return default
        return default if value is None else value

    async def _kv_set(self, key: str, value: Any) -> None:
        try:
            await self.put_kv_data(key, value)
        except Exception as exc:  # pragma: no cover
            logger.warning("[netease] KV 写入失败 {}: {}".format(key, exc))

    def _astrbot_super_admins(self) -> List[str]:
        """AstrBot 全局配置里的超级管理员（admins_id）。取不到就是空表。"""
        found: List[str] = []

        def eat(value: Any) -> None:
            if isinstance(value, str):
                found.extend(a for a in re.split(r"[,，\s]+", value) if a)
            elif isinstance(value, (list, tuple, set)):
                found.extend(str(a) for a in value if str(a).strip())

        sources = []
        for attr in ("get_config", "get_astrbot_config", "astrbot_config"):
            try:
                holder = getattr(self.context, attr, None)
                sources.append(holder() if callable(holder) else holder)
            except Exception:
                continue
        try:  # 有的版本把全局配置放在 AstrBotConfig 的单例里
            from astrbot.core import config as core_config  # type: ignore

            for attr in ("astrbot_config", "ASTRBOT_CONFIG", "GLOBAL_CONFIG"):
                sources.append(getattr(core_config, attr, None))
        except Exception:
            pass
        for src in sources:
            if src is None:
                continue
            for key in ("admins_id", "admins", "admin_id", "super_admins"):
                try:
                    if isinstance(src, dict):
                        eat(src.get(key))
                    else:
                        eat(getattr(src, key, None))
                except Exception:
                    continue
        if not found:
            # 兜底：Context 拿不到就直读磁盘（AstrBot 的 cmd_config.json）
            for path in ("/AstrBot/data/cmd_config.json", "data/cmd_config.json"):
                try:
                    import json as _json

                    with open(path, "r", encoding="utf-8-sig") as fh:
                        eat(_json.load(fh).get("admins_id"))
                    if found:
                        break
                except Exception:
                    continue
        return [a for a in found if a]

    def _is_admin(self, event: AstrMessageEvent) -> bool:
        """超级管理员判定：平台角色 → AstrBot 全局 admins_id → 插件里手填的账号。"""
        checker = getattr(event, "is_admin", None)
        if callable(checker):
            try:
                if checker():
                    return True
            except Exception:
                pass
        sender = str(event.get_sender_id() or "")
        try:
            role = str(getattr(event, "role", "") or "")
            if role in ("admin", "owner", "superadmin", "super_admin"):
                return True
        except Exception:
            pass
        if sender and sender in self._astrbot_super_admins():
            return True
        admins = self._c("admins", []) or []
        if isinstance(admins, str):
            admins = [a for a in re.split(r"[,，\s]+", admins) if a]
        return bool(sender) and sender in [str(a).strip() for a in admins]

    def _deny_write(self, event: AstrMessageEvent) -> Optional[str]:
        if self._is_admin(event):
            return None
        return (
            "这个操作会改外部状态（评论/私信/切歌/改歌单），"
            "只有超级管理员能用。\n"
            "要放开：AstrBot 全局配置的 admins_id，或插件配置 admins 里填自己的账号 ID。"
        )

    def _deny_private_read(self, event: AstrMessageEvent) -> Optional[str]:
        if self._is_admin(event):
            return None
        return "这是网易云账号私有数据，仅管理员可查询。"

    async def _persist_cookie(self) -> None:
        await self._kv_set("cookie", self.client.cookie)
        await self._kv_set("cookie_cleared", False)
        try:
            if self.cfg is not None and hasattr(self.cfg, "save_config"):
                self.cfg["cookie"] = self.client.cookie
                self.cfg.save_config()
        except Exception as exc:  # pragma: no cover
            logger.debug("[netease] 写回配置失败（不影响使用）：%s", exc)

    # ------------------------------------------------------------------ #
    # 文本解析
    # ------------------------------------------------------------------ #
    @staticmethod
    def _strip_prefix(event: AstrMessageEvent, prefixes: Tuple[str, ...]) -> str:
        raw = str(getattr(event, "message_str", "") or "").strip()
        raw = raw.lstrip("/!！。.、$")
        for prefix in sorted(prefixes, key=len, reverse=True):
            if raw.lower().startswith(prefix.lower()):
                return raw[len(prefix):].strip()
        return raw

    @staticmethod
    def _split(text: str) -> Tuple[str, str]:
        parts = re.split(r"\s+", (text or "").strip(), maxsplit=1)
        if not parts or not parts[0]:
            return "", ""
        return parts[0], (parts[1].strip() if len(parts) > 1 else "")

    # ------------------------------------------------------------------ #
    # 指令入口
    # ------------------------------------------------------------------ #
    @filter.command("ncm")
    async def cmd_ncm(self, event: AstrMessageEvent):
        """网易云音乐：搜索 / 歌词 / 评论 / 私信 / 歌单 / 登录"""
        async for result in self._dispatch_ncm(event):
            yield result

    @filter.command("网易云")
    async def cmd_netease(self, event: AstrMessageEvent):
        """网易云音乐（/ncm 的别名）"""
        async for result in self._dispatch_ncm(event):
            yield result

    @filter.command("一起听")
    async def cmd_together(self, event: AstrMessageEvent):
        """网易云一起听：加入房间 / 加歌 / 切歌 / 当前歌词"""
        rest = self._strip_prefix(event, ("一起听",))
        async for result in self._dispatch_together(event, rest):
            yield result

    @filter.regex(r"listen-together|roomId=")
    async def cmd_link(self, event: AstrMessageEvent):
        """把一起听分享链接直接甩给机器人，它就自己进房。"""
        text = (event.message_str or "").strip()
        parsed = parse_together_link(text)
        if not parsed:
            return
        room_id, inviter_id = parsed
        async for result in self._join_by_link(event, room_id, inviter_id):
            yield result

    # ------------------------------------------------------------------ #
    # 自然语言直达：模型不一定愿意调工具（实测 05:41 那次它直接编了句
    # 「刚放完《碎碎念》」，压根没调 netease_together_now）。
    # 所以「一起听 + 问现状」这种句子，这里确定性地直接答，不经过 LLM。
    # ------------------------------------------------------------------ #
    @filter.regex(
        r"^[\s/!！。.、$]*(?:姜若璃|小璃|若璃|小姜|ncm)?[\s，,、:：]*"
        r"(暂停|停一下|继续|继续放|继续听|接着放|继续播|恢复播放|播放|下一首|切下一首|下一曲|"
        r"上一首|切上一首|上一曲)[吧呀啊哈了啦~～。！!，,\s]*$"
    )
    async def _llm_say(self, event: AstrMessageEvent, fact: str, user_text: str = "") -> str:
        """动作我做完，话交给模型说。

        为什么不用 event.plain_result 直接回：主人要的是「她」说的话，不是面板。
        为什么不让流程继续跑：群里的 DirectReplyFastPath 会在 300ms 抢答，
        回一句跟音乐毫无关系的话（实测回过「我这儿没这词儿」）。
        所以这里拿着事实去问模型，问完就闭嘴。
        """
        try:
            provider = self.context.get_using_provider(event.unified_msg_origin)
        except Exception:
            provider = None
        if provider is None:
            return ""
        system_prompt = ""
        try:
            persona = self.context.persona_manager.get_default_persona_v3(
                event.unified_msg_origin
            )
            system_prompt = str(getattr(persona, "prompt", "") or "")
        except Exception:
            system_prompt = ""
        prompt = (
            "（这条不是新对话，是系统给你的现场播报，别当成用户在说话）\n"
            "用户刚说：{}\n"
            "刚刚真的发生的事：{}\n"
            "用你自己的口气回一句，一到两句，像平时聊天；"
            "不要「已为您」「操作成功」这种面板腔，不要复述格式，不要编造没发生的事。"
        ).format(user_text or "（没记下来）", fact)
        try:
            resp = await asyncio.wait_for(
                provider.text_chat(
                    prompt=prompt,
                    session_id=event.unified_msg_origin,
                    contexts=[],
                    system_prompt=system_prompt or None,
                ),
                timeout=30,
            )
            return str(getattr(resp, "completion_text", "") or "").strip()
        except Exception:
            return ""

    async def cmd_quick(self, event: AstrMessageEvent):
        """切歌 / 暂停 / 继续：动作我确定性地执行，话交给模型说。

        踩过两次坑：
          · 交给模型挑工具 → 它挑了 play_song，自己编关键词「小半 陈粒」去搜歌；
          · 全用模板 → 回复像监控面板，没有人味。
        所以动作自己干，回复不自己写：执行完直接放行，由 LLM 用当前状态生成。
        """
        text = (event.message_str or "").strip()
        # 指令形式（/一起听 xxx、$一起听 xxx）交给指令处理器，别插手
        if re.match(r"^[/!！$]\s*(一起听|ncm)", text) or re.match(
            r"^(一起听|ncm)\s+\S", text
        ):
            return

        # 句子里带着「我要听 / 放一首 / 换成…」这种具体歌曲意图时，这不是
        # 「随便切一首」，必须交给模型去点歌。踩过：用户说「换首歌，我要听富士山下」，
        # 这里命中「换首歌」直接发了 NEXT，切走的是下一首，富士山下压根没放。
        # 只处理「整句就是一个短口令」：暂停 / 继续 / 播放 / 下一首 / 上一首。
        # 其余全部交回模型去调工具、用自然语言回。踩过的坑：说「换首歌，我要听富士山下」
        # 被这里抢走发了 NEXT，真正的点歌被顶掉。
        core = self._strip_prefix(event, ("姜若璃", "小璃", "若璃", "小姜", "ncm"))
        core = core.strip(" \t\r\n，。！？~～, .!?、:：")
        if not re.fullmatch(
            r"(暂停|停一下|继续|继续放|继续听|接着放|继续播|恢复播放|播放|"
            r"下一首|切下一首|下一曲|上一首|切上一首|上一曲)[吧呀啊哈了啦]*",
            core,
        ):
            return

        room = await self._room()
        if not room:
            return

        action = None
        if core.startswith(("暂停", "停一下")):
            action = "pause"
        elif core.startswith(("继续", "接着放", "恢复播放", "播放")):
            action = "resume"
        elif core.startswith(("下一首", "切下一首", "下一曲")):
            action = "next"
        elif core.startswith(("上一首", "切上一首", "上一曲")):
            action = "prev"
        if action is None:
            return

        deny = self._deny_write(event)
        if deny:
            setattr(event, "_ncm_executed", {"action": action, "error": deny})
            self._last_action = {"action": action, "error": deny, "ts": time.time()}
            self._ctx_cache = None
            return

        try:
            if action == "pause":
                snapshot = await self.engine.set_playing(room, False)
            elif action == "resume":
                snapshot = await self.engine.set_playing(room, True)
            else:
                snapshot = await self.engine.step(room, action == "next")
        except (TogetherError, NcmError) as exc:
            # 失败也别自己写道歉词，把原因交给模型，以她的口吻说出来
            setattr(event, "_ncm_executed", {"action": action, "error": str(exc)})
            self._last_action = {"action": action, "error": str(exc), "ts": time.time()}
            self._ctx_cache = None
            return

        setattr(event, "_ncm_executed", {"action": action, "snapshot": snapshot})
        song0 = snapshot.get("song") or {}
        fact = ""
        if song0.get("name"):
            fact = "《{}》— {}，{}，{}".format(
                song0.get("name"),
                artist_text(song0),
                render.fmt_clock(snapshot.get("elapsed") or 0),
                {"PLAY": "正在放", "PAUSE": "已暂停"}.get(
                    (snapshot.get("playStatus") or "").upper(), "状态未知"
                ),
            )
        self._last_action = {
            "action": action,
            "snapshot": snapshot,
            "ts": time.time(),
            "fact": fact,
        }
        self._ctx_cache = None

        if self._c("let_llm_speak", True):
            move = {"pause": "把歌暂停了", "resume": "把歌继续放了",
                    "next": "切到了下一首", "prev": "切回了上一首"}.get(action, "动了播放器")
            fact = "{}，现在是{}".format(fact, move) if fact else move
            line = await self._llm_say(event, fact, event.message_str or "")
            yield event.plain_result(line or render.fmt_snapshot(snapshot, lean=True))
        else:
            yield event.plain_result(render.fmt_snapshot(snapshot, lean=True))
        # 别的插件（DirectReplyFastPath）会在这个空档再抢一句，掐断
        event.stop_event()
        return

    # ------------------------------------------------------------------ #
    # 明确点歌直达：切歌切到 X / 换成 X / 点歌 X / 来一首 X / 听 X
    # 为什么不让模型做：13:17 实测，群里 astrbot_plugin_private_companion 的
    # DirectReplyFastPath 在 303ms 就抢答了（回了「我这儿没这词儿」），
    # 工具循环压根没启动，歌一动没动。这种句子意思唯一，动作必须自己干。
    # ------------------------------------------------------------------ #
    @filter.regex(SWITCH_PATTERN)
    async def cmd_switch_song(self, event: AstrMessageEvent):
        """房主可搜索并添加歌曲，客人只可切换房间列表中已有歌曲。

        回复只写事实（切到哪首、谁的、还有多久），不再让别的链路插嘴。
        """
        text = (event.message_str or "").strip()
        if re.match(r"^[/!！$]\s*(一起听|ncm)", text) or re.match(
            r"^(一起听|ncm)\s+\S", text
        ):
            return
        matched = SWITCH_PATTERN.match(text)
        if not matched:
            return
        name = matched.group("ncm_name") or ""
        name = name.strip(" 　\t《》「」“”\"'，,、:：")
        # 只剥句尾的语气词，别动「起风了」「后来」「我怀念的」里的字
        name = re.sub(r"[吧呀啊呗嘛哦哈啦~～。！!，,\s]+$", "", name).strip()
        # 聊天口吻的句子别吃进来：带疑问 / 语气 / 虚词的都不是点歌
        # 疑问句不是点歌。注意别把歌名里的字当语气词：
        # 「哪里都是你」「后来」「我怀念的」都是真歌，误杀过一次。
        if len(name) < 2 or text.rstrip().endswith(("?", "？")) or any(
            w in name for w in ("什么", "怎么", "为什么", "哪儿", "啥", "呢", "吗", "吧", "呀", "呗", "嘛", "哦", "哈")
        ):
            return
        if re.fullmatch(r"(下一首|上一首|下一曲|上一曲|暂停|继续|播放|歌|首歌)", name):
            return

        deny = self._deny_write(event)
        if deny:
            yield event.plain_result(deny)
            event.stop_event()
            return
        room = await self._room()
        if not room:
            return

        try:
            hit = await self.engine.find_in_room(room, name)
            song = hit
            if self.engine.is_host and not song:
                song, _cands = await self._song_from_query(name)
            if not song:
                yield event.plain_result(
                    "客人模式只能切换房间已有歌曲，列表里没找到「{}」。\n"
                    "让房主添加这首歌后再点。".format(name)
                )
                event.stop_event()
                return  # 搜不到就交回模型/别处，别硬编
            if self.engine.is_host:
                snapshot = await self.engine.host_set_song(
                    str(song["id"]), int(song.get("duration") or 0)
                )
                await self._persist_host()
            else:
                snapshot = await self.engine.goto(
                    room, str(song["id"]), allow_add=False
                )
        except (TogetherError, NcmError) as exc:
            yield event.plain_result("切歌没成功：{}".format(exc))
            event.stop_event()
            return
        except Exception:
            return

        setattr(event, "_ncm_executed", {"action": "play", "snapshot": snapshot, "song": song})
        self._last_action = {
            "action": "play",
            "snapshot": snapshot,
            "song": song,
            "ts": time.time(),
            "fact": "《{}》— {}".format(song.get("name"), artist_text(song)),
        }
        self._ctx_cache = None
        fact = "已经切到《{}》— {}，房间里开始放了".format(
            song.get("name"), artist_text(song)
        )
        line = ""
        if self._c("let_llm_speak", True):
            line = await self._llm_say(event, fact, event.message_str or "")
        yield event.plain_result(line or fact)
        # 别的插件（DirectReplyFastPath）会在这个空档再抢一句，这里直接掐断
        event.stop_event()

    # ------------------------------------------------------------------ #
    # 退出一起听：同样是「意思唯一」的动作，自己干。
    # 13:48 实测：主人说「退出一起听去」，模型手上没有退出工具，
    # 它跑去调 netease_together_now 报了一遍状态，房间压根没退。
    # ------------------------------------------------------------------ #
    @filter.regex(CONFIRM_PATTERN)
    async def cmd_confirm_write(self, event: AstrMessageEvent):
        """用户回「确认」时执行待确认的写操作。

        没有待确认操作就直接放行，别把普通聊天里的「好」「可以」吃掉。
        """
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        item = self._pending_writes().get(umo)
        if not item:
            return
        if time.time() - float(item.get("ts") or 0) > 180:
            self._pending_writes().pop(umo, None)
            return
        item = self._take_pending(umo)
        if not item:
            return
        try:
            text = await self._apply_pending(item)
        except (NcmError, NcmAuthRequired) as exc:
            yield event.plain_result("没改成：{}".format(exc))
            event.stop_event()
            return
        yield event.plain_result(text)
        event.stop_event()

    @filter.regex(LEAVE_PATTERN)
    async def cmd_leave_together(self, event: AstrMessageEvent):
        text = (event.message_str or "").strip()
        if re.match(r"^[/!！$]\s*(一起听|ncm)", text):
            return
        deny = self._deny_write(event)
        if deny:
            yield event.plain_result(deny)
            event.stop_event()
            return
        room = await self._room()
        if not room:
            yield event.plain_result("现在没在房间里。")
            event.stop_event()
            return
        was_host = self.engine.is_host
        try:
            await self.engine.leave(room)
        except (TogetherError, NcmError) as exc:
            yield event.plain_result("退出没成功：{}".format(exc))
            event.stop_event()
            return
        self._room_id = ""
        await self._kv_set("room_id", "")
        self._ctx_cache = None
        self._last_action = {"action": "leave", "ts": time.time()}
        fact = "已经退出一起听房间" + ("，房间是我建的所以一起解散了" if was_host else "")
        line = ""
        if self._c("let_llm_speak", True):
            line = await self._llm_say(event, fact, text)
        yield event.plain_result(line or fact)
        event.stop_event()

    # ------------------------------------------------------------------ #
    # 自然对话：把房间现状塞进 LLM 上下文
    # ------------------------------------------------------------------ #
    @filter.on_llm_request()
    async def inject_room_context(self, event: AstrMessageEvent, req):
        """每轮对话前把「现在一起听在放什么」写进系统提示。

        这样用户说「这首歌谁唱的」「切了吧」「暂停一下」时，模型不用先调工具就知道现状。
        10 秒缓存，避免每条消息都打一次接口。
        """
        if not self._c("inject_room_context", True):
            return
        if not self.client.logged_in:
            return
        try:
            block = await self._room_context_block()
        except Exception:
            return
        if not block:
            return
        try:
            req.system_prompt = (getattr(req, "system_prompt", "") or "") + "\n\n" + block
        except Exception:
            pass

    async def _room_context_block(self) -> str:
        now = time.time()
        cached = getattr(self, "_ctx_cache", None)
        if cached and now - cached[0] < 10:
            return cached[1]
        room_id = self.engine.host_room_id or self._room_id or str(
            await self._kv_get("room_id", "") or ""
        )
        if not room_id:
            text = (
                "【网易云一起听】当前没有房间。用户想听歌时，可以先用 "
                "netease_together_create 建房，或让用户发房间链接过来。"
            )
            self._ctx_cache = (now, text)
            return text
        snapshot = await self.engine.snapshot(room_id)
        lines = ["【网易云一起听·实时状态】"]
        act = getattr(self, "_last_action", None)
        if act and time.time() - float(act.get("ts") or 0) < 25:
            verb = {
                "next": "切了下一首",
                "prev": "切回上一首",
                "pause": "按了暂停",
                "resume": "继续播放",
            }.get(str(act.get("action")), str(act.get("action")))
            if act.get("error"):
                lines.append(
                    "【本轮刚试过】你想{verb}，但没成功：{err}。"
                    "用她的口吻跟对方说一声，别用模板口吻。".format(
                        verb=verb, err=act["error"]
                    )
                )
            else:
                fact = str(act.get("fact") or "")
                lines.append(
                    "【本轮刚做过】你已经{verb}。{fact}"
                    "现在直接用你的人格说一两句话回应对方，可以顺口提一句这首，"
                    "不要复述字段、不要输出房间号、不要报列表序号。".format(
                        verb=verb, fact=(("房间现在是：" + fact + "。") if fact else "")
                    )
                )
        if snapshot.get("hostUnknown"):
            lines.append(
                "⚠️ 房间里最后一条播放命令是机器人自己发的，房主端已经停止上报，"
                "真实在放什么**未知**。回答时不要编造具体歌名，"
                "可以说「我这边没收到你手机的状态」，并请对方重新点一次「加入」。"
            )
        lines.append("房间：{}（{}）".format(room_id, "我是房主" if self.engine.is_host else "我在对方房间里"))
        song = snapshot.get("song") or {}
        if snapshot.get("hostUnknown"):
            lines.append(
                "播放状态：未知（我最后一次操作之后，房主端没有任何新命令，"
                "所以不要报歌名和进度，问一句「你那边还在听吗」就好）"
            )
        elif snapshot.get("songId"):
            lines.append(
                "正在放：{} — {}".format(song.get("name") or snapshot["songId"], artist_text(song))
            )
            lines.append(
                "进度：{} / {}（{}）".format(
                    _clock_text(snapshot.get("elapsed") or 0),
                    _clock_text(snapshot.get("duration") or 0),
                    {"PLAY": "播放中", "PAUSE": "已暂停"}.get(
                        snapshot.get("playStatus") or "", snapshot.get("playStatus") or ""
                    ),
                )
            )
            ids = snapshot.get("ids") or []
            if len(ids) > 1:
                lines.append("歌单第 {} / {} 首".format((snapshot.get("index") or 0) + 1, len(ids)))
        else:
            lines.append("房间里还没有在放的歌。")
        partner = snapshot.get("partner") or {}
        if snapshot.get("together") or partner:
            lines.append(
                "陪听：{}（uid {}）正在和我一起听".format(
                    partner.get("nickname") or "对方", partner.get("userId") or "?"
                )
            )
        else:
            lines.append("陪听：房间里只有我自己，对方还没进来。")
        if self.engine.is_host:
            left = self.engine.room_time_left
            if left:
                lines.append("房间剩余寿命：约 {:.0f} 分钟（到期会自动换新房间）".format(left / 60))
        lines.append(
            "说明：声音在对方手机上播放，你只能控制房间；切歌/暂停这类动作插件已经替你"
            "执行完了（看上面「本轮刚做过」），不要重复调工具，直接开口说话；"
            "要查实时状态用 netease_together_now。"
        )
        text = "\n".join(lines)
        self._ctx_cache = (now, text)
        return text

    @filter.command("点歌")
    async def cmd_diange(self, event: AstrMessageEvent):
        """点歌：搜索网易云并给出候选"""
        rest = self._strip_prefix(event, ("点歌",))
        if not rest:
            yield event.plain_result("用法：/点歌 晴天 周杰伦")
            return
        async for result in self._dispatch_ncm(event, forced=("search", rest)):
            yield result

    # ------------------------------------------------------------------ #
    # /ncm 路由
    # ------------------------------------------------------------------ #
    async def _dispatch_ncm(
        self, event: AstrMessageEvent, forced: Optional[Tuple[str, str]] = None
    ):
        if forced:
            sub, rest = forced
        else:
            rest = self._strip_prefix(event, ("ncm", "网易云音乐", "网易云"))
            if not rest:
                yield event.plain_result(render.help_text())
                return
            token, rest = self._split(rest)
            sub = _canon(NCM_ALIASES, token)
            if sub is None:
                # 没写子命令时把整句当搜索词，符合直觉
                sub, rest = "search", (token + (" " + rest if rest else ""))

        try:
            if sub == "help":
                yield event.plain_result(render.help_text())

            elif sub == "cookie":
                if not rest:
                    yield event.plain_result(
                        "用法：/ncm cookie MUSIC_U=xxxx; __csrf=yyyy\n"
                        "从浏览器登录 music.163.com 后，开发者工具 → Application → Cookies 复制。"
                    )
                    return
                if not self._is_admin(event):
                    yield event.plain_result("设置 Cookie 只有管理员能做。")
                    return
                self.client.set_cookie(rest)
                await self._persist_cookie()
                account = await self.client.account()
                if account.get("loggedIn"):
                    yield event.plain_result(
                        "Cookie 已保存，登录成功：{}（ID {}）".format(
                            account.get("nickname"), account.get("userId")
                        )
                    )
                else:
                    yield event.plain_result("Cookie 已保存，但没取到账号信息，可能已过期。")

            elif sub == "login":
                async for result in self._op_login(event, rest):
                    yield result

            elif sub == "qr":
                async for result in self._op_qrcode(event):
                    yield result

            elif sub == "logout":
                if not self._is_admin(event):
                    yield event.plain_result("只有管理员能清除登录态。")
                    return
                self.client.set_cookie("")
                await self._kv_set("cookie", "")
                yield event.plain_result("已清除本地 Cookie（配置项里的不会动）。")

            elif sub == "status":
                deny = self._deny_private_read(event)
                if deny:
                    yield event.plain_result(deny)
                    return
                yield event.plain_result(await self._op_status())

            elif sub == "search":
                if not rest:
                    yield event.plain_result("用法：/ncm 搜 歌名 [歌手]")
                    return
                songs = await self.client.search_songs(rest, limit=int(self._c("max_search", 8) or 8))
                if not songs:
                    yield event.plain_result("没搜到：{}".format(rest))
                    return
                yield event.plain_result(
                    render.fmt_song_list(songs, "「{}」结果：".format(rest))
                )

            elif sub == "song":
                async for result in self._op_song(event, rest):
                    yield result

            elif sub == "lyric":
                async for result in self._op_lyric(event, rest):
                    yield result

            elif sub == "comments":
                async for result in self._op_comments(event, rest):
                    yield result

            elif sub == "post_comment":
                async for result in self._op_post_comment(event, rest):
                    yield result

            elif sub == "playlists":
                deny = self._deny_private_read(event)
                if deny:
                    yield event.plain_result(deny)
                    return
                async for result in self._op_playlists(event, rest):
                    yield result

            elif sub == "recommend":
                deny = self._deny_private_read(event)
                if deny:
                    yield event.plain_result(deny)
                    return
                songs = await self.client.daily_recommend()
                if not songs:
                    yield event.plain_result("今天没有拿到推荐，检查 Cookie 是否有效。")
                    return
                yield event.plain_result(render.fmt_song_list(songs, "每日推荐："))

            elif sub == "history":
                deny = self._deny_private_read(event)
                if deny:
                    yield event.plain_result(deny)
                    return
                songs = await self.client.play_history(all_time="all" in rest.lower(), limit=15)
                if not songs:
                    yield event.plain_result("没有听歌记录。")
                    return
                lines = ["听歌排行："]
                for index, song in enumerate(songs, 1):
                    lines.append(
                        "{}. {} — {}（{} 次）".format(
                            index, song.get("name"), artist_text(song), song.get("playCount")
                        )
                    )
                yield event.plain_result(render.clip("\n".join(lines)))

            elif sub == "like":
                if not rest.strip().isdigit():
                    yield event.plain_result("用法：/ncm 喜欢 歌曲ID")
                    return
                deny = self._deny_write(event)
                if deny:
                    yield event.plain_result(deny)
                    return
                result = await self.client.like_song(rest.strip(), True)
                yield event.plain_result("已红心：歌曲 ID {}".format(result["songId"]))

            elif sub == "dm":
                async for result in self._op_dm(event, rest):
                    yield result

            elif sub == "audio":
                if not rest.strip().isdigit():
                    yield event.plain_result("用法：/ncm 音频 歌曲ID")
                    return
                url = await self.client.song_url(rest.strip())
                if not url:
                    yield event.plain_result("这首拿不到直链（可能 VIP / 无版权）。")
                else:
                    yield event.plain_result(url)

            else:
                yield event.plain_result(render.help_text())

        except NcmAuthRequired as exc:
            yield event.plain_result(str(exc))
        except (NcmError, TogetherError, CdpError) as exc:
            yield event.plain_result("网易云：{}".format(exc))
        except Exception as exc:  # pragma: no cover
            logger.exception("[netease] /ncm 处理失败")
            yield event.plain_result("处理失败：{}".format(exc))

    # ------------------------------------------------------------------ #
    # 账号相关操作
    # ------------------------------------------------------------------ #
    async def _op_login(self, event: AstrMessageEvent, rest: str):
        if not self._is_admin(event):
            yield event.plain_result("登录只有管理员能做。")
            return
        parts = rest.split()
        if len(parts) < 2:
            yield event.plain_result("用法：/ncm 登录 手机号 密码")
            return
        yield event.plain_result("正在登录…")
        await self.client.login_cellphone(parts[0], parts[1])
        await self._persist_cookie()
        account = await self.client.account()
        yield event.plain_result(
            "登录成功：{}（ID {}）\nCookie 已保存到插件 KV，重启后仍然有效。".format(
                account.get("nickname") or "网易云用户", account.get("userId")
            )
        )

    async def _op_qrcode(self, event: AstrMessageEvent):
        if not self._is_admin(event):
            yield event.plain_result("扫码登录只有管理员能做。")
            return
        info = await self.client.qrcode_create()
        path = self._make_qr_image(info["url"])
        if path:
            yield self._image_result(event, path, "扫码登录：用网易云 App 扫二维码")
        else:
            yield event.plain_result(
                "用网易云 App 打开这个链接确认登录：\n" + info["url"]
            )
        deadline = time.time() + float(self._c("qr_timeout", 120) or 120)
        last = ""
        while time.time() < deadline:
            await asyncio.sleep(3)
            result = await self.client.qrcode_check(info["key"])
            if result["code"] == 803:
                await self._persist_cookie()
                account = await self.client.account()
                yield event.plain_result(
                    "扫码登录成功：{}（ID {}）".format(
                        account.get("nickname") or result.get("nickname") or "",
                        account.get("userId") or "",
                    )
                )
                return
            if result["code"] == 800:
                yield event.plain_result("二维码已过期，重新发「/ncm 扫码」。")
                return
            if result["message"] != last:
                last = result["message"]
                logger.info("[netease] 扫码状态：%s", last)
        yield event.plain_result("等太久了，二维码作废。重新发「/ncm 扫码」。")

    def _make_qr_image(self, text: str) -> str:
        try:
            import qrcode  # 可选依赖
        except Exception:
            return ""
        try:
            qr = qrcode.QRCode(
                version=None,
                error_correction=qrcode.constants.ERROR_CORRECT_M,
                box_size=10,
                border=4,
            )
            qr.add_data(text)
            qr.make(fit=True)
            image = qr.make_image(fill_color="black", back_color="white")
            path = os.path.join(
                tempfile.gettempdir(), "ncm_qr_{}.png".format(int(time.time()))
            )
            image.save(path)
            return path
        except Exception as exc:  # pragma: no cover
            logger.debug("[netease] 生成二维码失败：%s", exc)
            return ""

    @staticmethod
    def _image_result(event: AstrMessageEvent, path: str, text: str):
        try:
            return event.image_result(path)
        except Exception:
            return event.plain_result(text + "\n" + path)

    async def _op_status(self) -> str:
        lines = []
        account = await self.client.account()
        if account.get("loggedIn"):
            lines.append(
                "账号：{}（ID {}）".format(
                    account.get("nickname") or "未命名", account.get("userId")
                )
            )
        else:
            lines.append("账号：未登录（发 /ncm cookie … 或 /ncm 扫码）")
        lines.append("Cookie：{}".format("已配置" if self.client.logged_in else "空"))
        try:
            room = await self.engine.current_room()
            if room["inRoom"]:
                lines.append(
                    "房间：{}（房主 {}）".format(room["roomId"], room["creatorId"] or "?")
                )
            else:
                lines.append("房间：不在任何一起听房间")
        except Exception as exc:
            lines.append("房间：读取失败（{}）".format(exc))
        return "\n".join(lines)

    async def _op_song(self, event: AstrMessageEvent, rest: str):
        if not rest:
            yield event.plain_result("用法：/ncm 歌 歌曲ID|歌名")
            return
        song, candidates = await self._song_from_query(rest)
        if not song:
            if candidates:
                yield event.plain_result(render.fmt_candidates(candidates, rest))
            else:
                yield event.plain_result("没找到：{}".format(rest))
            return
        lines = [fmt_song_block(song)]
        yield event.plain_result("\n".join(lines))

    async def _op_lyric(self, event: AstrMessageEvent, rest: str):
        if not rest:
            yield event.plain_result("用法：/ncm 词 歌曲ID|歌名")
            return
        song, candidates = await self._song_from_query(rest)
        if not song:
            if candidates:
                yield event.plain_result(render.fmt_candidates(candidates, rest))
            else:
                yield event.plain_result("没找到：{}".format(rest))
            return
        data = await self.client.lyric(song["id"])
        timeline = parse_lrc(data.get("lyric") or "")
        title = "{} — {}（{}）".format(song["name"], artist_text(song), duration_text(song.get("duration")))
        if not timeline:
            raw = (data.get("lyric") or "").strip()
            if not raw:
                yield event.plain_result(title + "\n（没有歌词）")
                return
            yield event.plain_result(render.clip(title + "\n" + raw, 1200))
            return
        window = lyric_window(timeline, 0.0, span=14)
        yield event.plain_result(render.fmt_lyric_window(window, title, hint=False))

    async def _op_comments(self, event: AstrMessageEvent, rest: str):
        token, tail = self._split(rest)
        if not token.isdigit():
            yield event.plain_result("用法：/ncm 评论 歌曲ID [页码]")
            return
        page = 1
        if tail.strip().isdigit():
            page = max(1, int(tail.strip()))
        offset = (page - 1) * 20
        data = await self.client.comments(token, limit=20, offset=offset)
        song = await self.client.song_info(token)
        yield event.plain_result(render.fmt_comment_list(data, song, page))

    async def _op_post_comment(self, event: AstrMessageEvent, rest: str):
        deny = self._deny_write(event)
        if deny:
            yield event.plain_result(deny)
            return
        token, content = self._split(rest)
        if not token.isdigit() or not content:
            yield event.plain_result("用法：/ncm 评歌 歌曲ID 评论内容")
            return
        result = await self.client.post_comment(token, content)
        yield event.plain_result(
            "评论已发（ID {}）：{}".format(result.get("commentId") or "?", result.get("content"))
        )

    async def _op_playlists(self, event: AstrMessageEvent, rest: str):
        deny = self._deny_private_read(event)
        if deny:
            yield event.plain_result(deny)
            return
        if rest.strip().isdigit():
            detail = await self.client.playlist_detail(rest.strip())
            yield event.plain_result(
                render.fmt_song_list(
                    detail["songs"],
                    "歌单「{}」（{} 首）：".format(detail["name"], detail["count"]),
                )
            )
            return
        playlists = await self.client.user_playlists()
        if not playlists:
            yield event.plain_result("没有歌单。")
            return
        lines = ["我的歌单："]
        for pl in playlists[:15]:
            lines.append(
                "{} {}（{} 首）{}".format(
                    pl["id"], pl["name"], pl["count"], "" if pl["mine"] else "·收藏"
                )
            )
        lines.append("→ /ncm 歌单 ID 查看内容")
        yield event.plain_result(render.clip("\n".join(lines)))

    async def _op_dm(self, event: AstrMessageEvent, rest: str):
        # 三种用法：/ncm 私信（看会话）、/ncm 私信 记录 UID、/ncm 私信 UID 内容
        deny = self._deny_private_read(event)
        if deny:
            yield event.plain_result(deny)
            return
        if not rest.strip():
            threads = await self.client.private_threads(20)
            if not threads:
                yield event.plain_result("没有私信会话。")
                return
            lines = ["📮 私信会话"]
            me = ""
            try:
                me = str((await self.client.account()).get("userId") or "")
            except Exception:
                me = ""
            for item in threads[:10]:
                user = item.get("user") or {}
                to_id = str(user.get("toUserId") or "")
                from_id = str(user.get("fromUserId") or "")
                # 会话里「对方」是谁：自己发出的就是 toUserId，收到的就是 fromUserId
                peer = from_id if (me and to_id == me) else (from_id or to_id)
                name = user.get("nickname") or peer or "?"
                unread = int(item.get("newMsgCount") or user.get("newMsgCount") or 0)
                lines.append(
                    "· {}{}".format(name, "（{} 条未读）".format(unread) if unread else "")
                )
            lines.append("→ /ncm 私信 记录 UID 看内容")
            yield event.plain_result(render.clip("\n".join(lines)))
            return

        token, content = self._split(rest)
        # /ncm 私信 记录 123456
        if token in ("记录", "历史", "record", "history") and content.strip().isdigit():
            user_id = content.strip()
            records = await self.client.together_records(user_id, limit=50)
            if not records:
                yield event.plain_result("跟这个人还没有一起听记录。")
                return
            total = sum(r["minutes"] for r in records)
            lines = [
                "🎧 和 {} 的一起听记录：{} 次，共 {} 分钟".format(
                    user_id, len(records), total
                )
            ]
            for r in records[:12]:
                lines.append(
                    "· {} 分钟  {}".format(
                        r["minutes"], (r["roomId"] or "")[:24] or "（无房间号）"
                    )
                )
            yield event.plain_result(render.clip("\n".join(lines)))
            return

        deny = self._deny_write(event)
        if deny:
            yield event.plain_result(deny)
            return
        if not token.isdigit() or not content:
            yield event.plain_result(
                "用法：\n"
                "/ncm 私信              看会话列表\n"
                "/ncm 私信 记录 UID     看一起听记录\n"
                "/ncm 私信 UID 内容     发私信"
            )
            return
        await self.client.send_private_message(token, content)
        yield event.plain_result("私信已发到 {}。".format(token))

    # ------------------------------------------------------------------ #
    # 一起听路由
    # ------------------------------------------------------------------ #
    async def _dispatch_together(self, event: AstrMessageEvent, rest: str):
        if not rest:
            rest = "状态"
        token, tail = self._split(rest)
        sub = _canon(TOGETHER_ALIASES, token)
        if sub is None:
            # 不认识的词：先猜它是不是在问「现在放什么」，别再拿它去搜歌。
            # 实测踩过：/一起听 现在放什么 → 被当成关键词搜出五首歌，用户一脸问号。
            plain = (rest or "").strip()
            if _looks_like_status_ask(plain):
                sub, tail = "status", ""
            elif _looks_like_add_ask(plain):
                sub, tail = "add", plain
            else:
                sub, tail = "unknown", plain

        try:
            if sub == "join":
                async for result in self._tg_join(event, tail):
                    yield result

            elif sub == "diagnose":
                deny = self._deny_private_read(event)
                if deny:
                    yield event.plain_result(deny)
                    return
                async for result in self._tg_diagnose(event):
                    yield result

            elif sub == "takeover":
                deny = self._deny_write(event)
                if deny:
                    yield event.plain_result(deny)
                    return
                # 强行接管账号当前所在的房间（多实例抢房时的逃生口）
                try:
                    current = await self.engine.current_room()
                except NcmError as exc:
                    yield event.plain_result("读不到当前房间：{}".format(exc))
                    return
                if not current.get("inRoom"):
                    yield event.plain_result("账号现在不在任何一起听房间里，直接 /一起听 建房 就行。")
                    return
                await self.engine.host_attach(
                    current["roomId"], str(current.get("creatorId") or "")
                )
                self._room_id = current["roomId"]
                await self._kv_set("room_id", current["roomId"])
                await self._persist_host()
                yield event.plain_result(
                    "已接管房间 {}（房主 {}）。\n心跳继续发着，房间不会掉。".format(
                        current["roomId"], current.get("creatorId") or "?"
                    )
                )

            elif sub == "link":
                if not self.engine.is_host:
                    yield event.plain_result(
                        "只有自己建的房间才有分享链接。先「/一起听 建房」。"
                    )
                    return
                links = self.engine.host_links()
                yield event.plain_result(
                    "房间 {}（房主 {}）\n\n发给对方：\n{}".format(
                        self.engine.host_room_id, "自己", links["official"]
                    )
                )

            elif self.engine.is_host and sub in (
                "add",
                "goto",
                "pause",
                "resume",
                "seek",
                "next",
                "prev",
            ):
                async for result in self._tg_host_control(event, sub, tail):
                    yield result

            elif sub == "status":
                if self.engine.idle_closed:
                    yield event.plain_result(
                        "房间到期了（到 30 分钟上限，当时房间里没人听，就没有自动重建）。\n"
                        "想继续听就说一声，我重新开一个；或者在对话里直接说「一起听歌」。"
                    )
                    return
                if self.engine.host_lost:
                    yield event.plain_result(
                        "房间已经结束了（心跳连续失败，服务端判失效，或者被另一台设备顶掉了）。\n"
                        "发「/一起听 建房」重新开一个，链接会换新的。"
                    )
                    return
                room = await self._room()
                snapshot = await self.engine.snapshot(room)
                # 顺便查一次「谁在陪我听」（房主的 playlist/get 里没有成员列表）
                try:
                    extra = await self.engine.presence(snapshot)
                    if extra:
                        snapshot = dict(snapshot)
                        snapshot.update(
                            {k: v for k, v in extra.items() if k in (
                                "users", "memberCount", "roomStatus", "together",
                                "partner", "partnerId",
                            ) and v not in (None, "", [], {})}
                        )
                except Exception:
                    pass
                yield event.plain_result(render.fmt_snapshot(snapshot))

            elif sub == "unknown":
                # 既不是指令、也不像搜歌：给现状 + 用法，别自作主张去搜
                room = await self._room()
                if room:
                    snapshot = await self.engine.snapshot(room)
                    try:
                        extra = await self.engine.presence(snapshot)
                        if extra:
                            snapshot = dict(snapshot)
                            snapshot.update(
                                {k: v for k, v in extra.items() if k in (
                                    "users", "memberCount", "roomStatus", "together",
                                    "partner", "partnerId",
                                ) and v not in (None, "", [], {})}
                            )
                    except Exception:
                        pass
                    yield event.plain_result(render.fmt_snapshot(snapshot))
                yield event.plain_result(
                    "「{}」我不认识这条指令。\n"
                    "看现状：/一起听 状态　加歌：/一起听 加 歌名　切歌：/一起听 下一首\n"
                    "全部用法：/一起听 帮助".format(tail or rest)
                )

            elif sub == "room":
                room = await self._room()
                async for result in self._tg_room(event, room):
                    yield result

            elif sub == "add":
                async for result in self._tg_play(event, tail):
                    yield result

            elif sub == "goto":
                async for result in self._tg_play(event, tail):
                    yield result

            elif sub == "pause":
                deny = self._deny_write(event)
                if deny:
                    yield event.plain_result(deny)
                    return
                snapshot = await self.engine.set_playing(await self._room(), False)
                yield event.plain_result(render.fmt_snapshot(snapshot))

            elif sub == "resume":
                deny = self._deny_write(event)
                if deny:
                    yield event.plain_result(deny)
                    return
                snapshot = await self.engine.set_playing(await self._room(), True)
                yield event.plain_result(render.fmt_snapshot(snapshot))

            elif sub == "seek":
                deny = self._deny_write(event)
                if deny:
                    yield event.plain_result(deny)
                    return
                seconds = tail.strip()
                if not re.fullmatch(r"\d{1,6}", seconds):
                    yield event.plain_result("用法：/一起听 快进 秒数（0-999999）")
                    return
                room_id = await self._room()
                want = float(seconds)
                current = await self.engine.snapshot(room_id)
                duration = float(current.get("duration") or 0)
                if duration and want > duration:
                    yield event.plain_result(
                        "这首只有 {}，跳不到 {}。已经按结尾处理。".format(
                            render.fmt_clock(duration), render.fmt_clock(want)
                        )
                    )
                    want = max(0.0, duration - 1.0)
                snapshot = await self.engine.seek(room_id, want)
                yield event.plain_result(render.fmt_snapshot(snapshot))

            elif sub in ("next", "prev"):
                deny = self._deny_write(event)
                if deny:
                    yield event.plain_result(deny)
                    return
                snapshot = await self.engine.step(await self._room(), sub == "next")
                yield event.plain_result(render.fmt_snapshot(snapshot))

            elif sub == "remove":
                deny = self._deny_write(event)
                if deny:
                    yield event.plain_result(deny)
                    return
                if not self.engine.is_host:
                    yield event.plain_result("删歌得由房主来（房间歌单是两边共写的，只有房主能改写）。")
                    return
                target = tail.strip()
                if not target:
                    yield event.plain_result("用法：/一起听 删 歌曲ID")
                    return
                ids = await self.engine.host_remove_song(target)
                await self._persist_host()
                yield event.plain_result("已删掉 {}，歌单还剩 {} 首。".format(target, len(ids)))

            elif sub == "clear":
                deny = self._deny_write(event)
                if deny:
                    yield event.plain_result(deny)
                    return
                if not self.engine.is_host:
                    yield event.plain_result("清空歌单得由房主来。")
                    return
                await self.engine.host_clear_list()
                await self._persist_host()
                yield event.plain_result("房间歌单已清空。")

            elif sub == "move":
                deny = self._deny_write(event)
                if deny:
                    yield event.plain_result(deny)
                    return
                if not self.engine.is_host:
                    yield event.plain_result("调整顺序得由房主来。")
                    return
                parts = tail.split()
                if len(parts) != 2 or not parts[1].isdigit():
                    yield event.plain_result("用法：/一起听 拖 歌曲ID 位置（位置从 1 开始）")
                    return
                ids = await self.engine.host_move_song(parts[0], int(parts[1]) - 1)
                await self._persist_host()
                index = ids.index(parts[0]) + 1 if parts[0] in ids else "?"
                yield event.plain_result(
                    "已把 {} 挪到第 {} 位（共 {} 首）。".format(parts[0], index, len(ids))
                )

            elif sub == "mode":
                deny = self._deny_write(event)
                if deny:
                    yield event.plain_result(deny)
                    return
                if not self.engine.is_host:
                    yield event.plain_result("切播放模式得由房主来。")
                    return
                word = tail.strip().lower()
                table = {
                    "随机": "RANDOM", "random": "RANDOM", "shuffle": "RANDOM",
                    "顺序": "ORDER_LOOP", "order": "ORDER_LOOP", "loop": "ORDER_LOOP",
                    "单曲": "SINGLE_LOOP", "single": "SINGLE_LOOP",
                }
                mode = table.get(word)
                if not mode:
                    yield event.plain_result(
                        "用法：/一起听 模式 随机 | 顺序 | 单曲"
                    )
                    return
                await self.engine.host_set_mode(mode)
                await self._persist_host()
                yield event.plain_result("播放模式已切成 {}。".format(mode))

            elif sub == "like":
                deny = self._deny_write(event)
                if deny:
                    yield event.plain_result(deny)
                    return
                snapshot = await self.engine.snapshot(await self._room())
                song_id = str(snapshot.get("songId") or "")
                if not song_id:
                    yield event.plain_result("房间里现在没有歌。")
                    return
                await self.client.like_song(song_id)
                name = (snapshot.get("song") or {}).get("name") or song_id
                yield event.plain_result("已红心：{}".format(name))

            elif sub == "lyric":
                room = await self._room()
                snapshot = await self.engine.current_lyric(room)
                title = "🎧 {}".format(
                    (snapshot.get("song") or {}).get("name") or snapshot.get("songId")
                )
                yield event.plain_result(
                    render.fmt_lyric_window(snapshot.get("lyrics") or [], title)
                )

            elif sub == "watch":
                await self._add_watcher(event)
                yield event.plain_result("这个会话已订阅换歌播报。")

            elif sub == "unwatch":
                await self._remove_watcher(event)
                yield event.plain_result("已取消订阅。")

            elif sub == "card":
                deny = self._deny_write(event)
                if deny:
                    yield event.plain_result(deny)
                    return
                room = await self._room()
                if not room:
                    yield event.plain_result("现在没在房间里，先建房或进房。")
                    return
                if not (self.engine.is_host and self.engine.host_room_id == str(room)):
                    yield event.plain_result(
                        "这个房间不是我建的，卡片只能由房主那边发。"
                    )
                    return
                link = self.engine.host_links()["official"]
                title = "一起听歌"
                cover = ""
                try:
                    snap = await self.engine.snapshot(room)
                    title = str((snap.get("song") or {}).get("name") or title)
                    cover = self._cover_of(snap)
                except Exception:
                    pass
                ok = await self._send_card(
                    event.unified_msg_origin,
                    link,
                    title,
                    "点开进来一起听",
                    self._self_uin(event),
                    cover,
                    room,
                )
                yield event.plain_result(
                    "卡片发出去了，点开就能进。" if ok else "卡片没发出去，用这个链接：\n" + link
                )

            elif sub == "leave":
                deny = self._deny_write(event)
                if deny:
                    yield event.plain_result(deny)
                    return
                room = await self._room()
                await self.engine.leave(room)
                self._room_id = ""
                await self._kv_set("room_id", "")
                yield event.plain_result("已退出房间 {}。".format(room))

            elif sub == "create":
                deny = self._deny_write(event)
                if deny:
                    yield event.plain_result(deny)
                    return
                async for result in self._tg_create(event):
                    yield result

            elif sub == "invite":
                deny = self._deny_write(event)
                if deny:
                    yield event.plain_result(deny)
                    return
                async for result in self._tg_invite(event, tail):
                    yield result

            else:
                yield event.plain_result(render.help_text())

        except TogetherError as exc:
            yield event.plain_result(str(exc))
        except NcmAuthRequired as exc:
            yield event.plain_result(str(exc))
        except (NcmError, CdpError) as exc:
            yield event.plain_result("一起听：{}".format(exc))
        except Exception as exc:  # pragma: no cover
            logger.exception("[netease] 一起听处理失败")
            yield event.plain_result("一起听失败：{}".format(exc))

    # ------------------------------------------------------------------ #
    # 一起听具体动作
    # ------------------------------------------------------------------ #
    async def _join_by_link(self, event: AstrMessageEvent, room_id: str, inviter_id: str):
        """收到分享链接就直接进房。已经在自己房里时先说清楚，别偷偷退掉。"""
        deny = self._deny_write(event)
        if deny:
            yield event.plain_result(deny)
            return
        me = ""
        try:
            me = await self.engine.my_uid()
        except Exception:
            pass
        if self.engine.is_host:
            if room_id == self.engine.host_room_id:
                yield event.plain_result("这就是我自己建的房间，已经在里面了。")
                return
            yield event.plain_result(
                "我现在自己开着房间 {}，一个账号只能待在一个房间里。\n"
                "真要进别人的房间，先发「/一起听 退出」把这边关掉，再把链接发我一次。".format(
                    self.engine.host_room_id
                )
            )
            return
        if not inviter_id:
            yield event.plain_result(
                "链接里没找到邀请人 ID（inviterId / inviterUid），\n"
                "麻烦发完整链接，或者用「/一起听 加入 房间号 邀请人ID」。"
            )
            return
        if me and inviter_id == me:
            yield event.plain_result(
                "这个链接的邀请人就是我自己的账号（{}），换个「他建的房间」链接给我。".format(me)
            )
            return
        try:
            result = await self.engine.join(room_id, inviter_id)
        except (TogetherError, NcmError) as exc:
            yield event.plain_result("进房失败：{}".format(exc))
            return
        self._room_id = room_id
        await self._kv_set("room_id", room_id)
        snapshot = result.get("snapshot") if isinstance(result, dict) else None
        head = "🔗 已经进房：{}（邀请人 {}）".format(room_id, inviter_id)
        if snapshot:
            yield event.plain_result(head + "\n\n" + render.fmt_snapshot(snapshot))
        else:
            yield event.plain_result(head + "\n发「/一起听 状态」看看在放什么。")

    async def _tg_join(self, event: AstrMessageEvent, tail: str):
        # 允许直接贴链接：/一起听 加入 https://st.music.163.com/listen-together/share/?...
        deny = self._deny_write(event)
        if deny:
            yield event.plain_result(deny)
            return
        linked = parse_together_link(tail)
        if linked:
            async for result in self._join_by_link(event, linked[0], linked[1]):
                yield result
            return
        parts = tail.split()
        # 房间号可能是纯数字，也可能是 375045eb…_1795972160 这种带下划线的长串（自建房就是）
        ok_room = len(parts) >= 1 and re.fullmatch(r"[A-Za-z0-9_\-]{4,80}", parts[0] or "")
        ok_inviter = len(parts) >= 2 and parts[1].isdigit()
        if not ok_room or not ok_inviter:
            yield event.plain_result(
                "用法：/一起听 加入 房间号 邀请人ID\n"
                "房间号从网易云「一起听」邀请卡片/私信里看；邀请人ID 是对方的纯数字账号。"
            )
            return
        room_id, inviter_id = parts[0], parts[1]
        result = await self.engine.join(room_id, inviter_id)
        self._room_id = room_id
        await self._kv_set("room_id", room_id)
        yield event.plain_result(
            render.fmt_snapshot(result["snapshot"]) + "\n已进房，可以直接「/一起听 加 歌名」。"
        )

    async def _tg_room(self, event: AstrMessageEvent, room_id: str):
        snapshot = await self.engine.snapshot(room_id)
        ids = snapshot.get("ids") or []
        if not ids:
            yield event.plain_result("房间列表是空的。")
            return
        details: List[Dict[str, Any]] = []
        try:
            details = await self.client.song_detail(ids[:15])
        except NcmError:
            details = []
        lines = ["🎧 房间 {} · {} 首：".format(room_id, snapshot.get("total") or len(ids))]
        if details:
            for index, song in enumerate(details):
                mark = "▶" if str(song["id"]) == str(snapshot.get("songId")) else " "
                lines.append("{} {}. {} — {}".format(mark, index + 1, song["name"], artist_text(song)))
        else:
            for index, song_id in enumerate(ids[:15]):
                mark = "▶" if song_id == snapshot.get("songId") else " "
                lines.append("{} {}. ID {}".format(mark, index + 1, song_id))
        if len(ids) > 15:
            lines.append("…共 {} 首".format(len(ids)))
        yield event.plain_result(render.clip("\n".join(lines), 1400))

    async def _tg_play(self, event: AstrMessageEvent, keyword: str):
        deny = self._deny_write(event)
        if deny:
            yield event.plain_result(deny)
            return
        keyword = (keyword or "").strip()
        if not keyword:
            yield event.plain_result("用法：/一起听 加 歌名|歌曲ID")
            return
        room_id = await self._room()
        song = await self.engine.find_in_room(room_id, keyword)
        if not song:
            yield event.plain_result(
                "客人模式只能切换房间已有歌曲，列表里没找到「{}」。\n"
                "发「/一起听 房间」查看列表，或让房主添加这首歌。".format(keyword)
            )
            return
        snapshot = await self.engine.goto(room_id, song["id"], allow_add=False)
        yield event.plain_result(
            "已切到：{} — {}\n\n{}".format(
                song["name"],
                artist_text(song),
                render.fmt_snapshot(snapshot),
            )
        )

    async def _tg_create(self, event: AstrMessageEvent):
        """建房：优先纯 HTTP（Linux/Docker 可用），失败再退回本机客户端 CDP。"""
        try:
            info = await self.engine.host_create()
        except NcmAuthRequired:
            raise
        except (TogetherError, NcmError) as exc:
            if self.cdp.supported:
                yield event.plain_result(
                    "纯 HTTP 建房没成功（{}），改用本机客户端。".format(exc)
                )
                result = await self.cdp.create_room()
                room_id = str(result.get("roomId") or "")
                self._room_id = room_id
                await self._kv_set("room_id", room_id)
                yield event.plain_result(
                    "客户端建房成功：roomId={}（状态 {}）\n"
                    "接着用「/一起听 邀请 对方网易云ID」发原生邀请。".format(
                        room_id, result.get("status")
                    )
                )
                return
            raise TogetherError(
                "建房失败：{}\n"
                "检查 Cookie 是否是完整登录态（要带 MUSIC_U 和 __csrf），"
                "再发「/一起听 诊断」看是哪一层的问题。".format(exc)
            )

        room_id = info["roomId"]
        already = bool(info.get("alreadyInRoom"))
        stored = await self._kv_get("host_room", {})
        stored_room = str((stored or {}).get("roomId") or "") if isinstance(stored, dict) else ""
        # 同一个账号只能待在一个一起听房间里。如果服务端说「我已经在房间里」，
        # 而这个房间又不是我们自己记着的那个，说明有另一个实例/另一台设备在占着，
        # 直接接管会把那边的心跳和歌单搅在一起（实测两边会互相把房间关掉）。
        if already and stored_room and room_id != stored_room:
            yield event.plain_result(
                "账号已经在另一个房间 {} 里了（可能是另一个 AstrBot 实例或你手机）。\n"
                "强行接管会让两边互相踢，所以先停下来：\n"
                "  · 确认要用这个房间：/一起听 接管\n"
                "  · 想重开一个：先 /一起听 退出，再 /一起听 建房".format(stored_room)
            )
            return
        self._room_id = room_id
        await self._kv_set("room_id", room_id)
        await self._persist_host()

        note = "（账号本来就在房间里，已接管这个房间）" if info.get("alreadyInRoom") else ""
        link = info["links"]["official"]
        song_title = "一起听歌"
        cover = ""
        try:
            snap = await self.engine.snapshot(room_id)
            name = str((snap.get("song") or {}).get("name") or "")
            if name:
                song_title = name
            cover = self._cover_of(snap)
        except Exception:
            pass
        card_ok = await self._send_card(
            event.unified_msg_origin,
            link,
            song_title,
            "点开进来一起听",
            self._self_uin(event),
            cover,
            room_id,
        )
        lines = [
            "🪄 建房成功{}".format(note),
            "房间号：{}   房主ID：{}".format(room_id, info["creatorId"]),
            "心跳已开：每 3 秒一次，房间会一直活着。",
            "",
            ("上面的卡片就是邀请，点开直接进房。" if card_ok else "把下面的链接发给对方，手机点开就进房间："),
            ("" if card_ok else link),
            "",
            "或者直接发原生邀请：/一起听 邀请 对方网易云ID",
            "进房后就能：/一起听 加 晴天 周杰伦   /一起听 暂停   /一起听 歌词",
            "",
            "注意：声音在对方手机里放，机器人只负责房间状态和歌单。",
        ]
        yield event.plain_result("\n".join(lines))

    def _card_app(self) -> str:
        """卡片模板。structmsg 行不通时可以换成 com.tencent.music.lua。"""
        try:
            v = str(self.config.get("together_card_app") or "").strip()
        except Exception:
            v = ""
        return v or "com.tencent.structmsg"

    @staticmethod
    def _self_uin(event: Any) -> str:
        """取 bot 自己的 QQ 号：ark 卡的 extra.uin 缺了就会「发送者版本过低」。"""
        try:
            return str(event.get_self_id() or "")
        except Exception:
            return ""

    @staticmethod
    def _cover_of(snap: Any) -> str:
        try:
            song = (snap or {}).get("song") or {}
            return str(song.get("pic") or song.get("picUrl") or "")
        except Exception:
            return ""

    def _together_card(
        self,
        link: str,
        title: str = "一起听歌",
        desc: str = "",
        uin: str = "",
        preview: str = "",
    ) -> Any:
        """网易云「一起听」分享卡片（QQ 的 structmsg 音乐卡）。

        QQ 判定一张 ark 卡能不能渲染，看的是 `extra.appid` + `extra.uin` +
        `config` 这一组「发送方是谁」。缺了 extra，客户端就只显示
        「发送者版本过低，无法显示该内容」——所以 uin 必须带上。
        """
        cls = TogetherCard if (_RAW_JSON_READY and TogetherCard is not None) else Json
        if cls is None:
            return None
        song = (title or "一起听歌").strip() or "一起听歌"
        now = int(time.time())
        music: Dict[str, Any] = {
            "app_type": 1,
            "appid": 100495085,
            "ctime": now,
            "title": song,
            "desc": (desc or "点开这张卡片，进来和我一起听").strip(),
            "jumpUrl": link,
            "musicUrl": link,
            "tag": "网易云音乐",
            "tagIcon": "https://s1.music.126.net/style/favicon.ico",
        }
        if preview:
            music["preview"] = preview
        return cls(
            {
                "app": self._card_app(),
                "config": {
                    "autosize": True,
                    "ctime": now,
                    "forward": True,
                    "type": "normal",
                },
                "desc": "音乐",
                "extra": {
                    "app_type": 1,
                    "appid": 100495085,
                    "uin": str(uin or ""),
                },
                "meta": {"music": music},
                "prompt": "[分享]我在网易云音乐邀请你一起听歌",
                "ver": "0.0.0.1",
                "view": "music",
            }
        )

    async def _fetch_bytes(self, url: str) -> bytes:
        if not url:
            return b""
        try:
            import aiohttp

            timeout = aiohttp.ClientTimeout(total=8)
            async with aiohttp.ClientSession(timeout=timeout) as sess:
                async with sess.get(url) as resp:
                    if resp.status != 200:
                        return b""
                    return await resp.read()
        except Exception:
            return b""

    def _card_mode(self) -> str:
        try:
            v = str(self.config.get("card_mode") or "").strip().lower()
        except Exception:
            v = ""
        return v or "image"

    async def _send_image_card(
        self,
        umo: str,
        link: str,
        title: str = "一起听歌",
        desc: str = "",
        room_id: str = "",
        preview: str = "",
    ) -> bool:
        """图片卡：QQ 不校验 ark 版本，封面 + 二维码，扫码即进。"""
        if MessageChain is None or Image is None:
            return False
        try:
            cover = await self._fetch_bytes(preview)
            png = card_render.render_card(link, title, desc, room_id, cover or None)
            if not png:
                return False
            import tempfile, hashlib

            name = "together_card_{}.png".format(
                hashlib.md5((room_id or link).encode()).hexdigest()[:10]
            )
            path = os.path.join(tempfile.gettempdir(), name)
            with open(path, "wb") as fh:
                fh.write(png)
            await self.context.send_message(umo, MessageChain([Image.fromFileSystem(path)]))
            return True
        except Exception as exc:
            logger.warning("[netease] 图片卡发送失败: %s", exc)
            return False

    async def _send_card(
        self,
        umo: str,
        link: str,
        title: str = "一起听歌",
        desc: str = "",
        uin: str = "",
        preview: str = "",
        room_id: str = "",
    ) -> bool:
        mode = self._card_mode()
        ok = False
        if mode in ("image", "both"):
            ok = await self._send_image_card(
                umo, link, title, desc, room_id, preview
            )
        if mode in ("json", "both"):
            card = self._together_card(link, title, desc, uin, preview)
            if card is not None and MessageChain is not None:
                try:
                    await self.context.send_message(umo, MessageChain([card]))
                    ok = True
                except Exception as exc:
                    logger.warning("[netease] 卡片发送失败: %s", exc)
        return ok

    async def _persist_host(self) -> None:
        state = self.engine.host_state()
        try:
            await self._kv_set("host_room", state or {})
        except Exception:
            pass

    async def _tg_diagnose(self, event: AstrMessageEvent):
        """/一起听 诊断：把「登录 / eapi 通道 / 房间」三层分开报，省得猜。"""
        lines: List[str] = []
        try:
            account = await self.client.account()
        except NcmError as exc:
            account = {}
            lines.append("账号接口：失败（{}）".format(exc))
        uid = str(account.get("userId") or "")
        lines.append(
            "登录：{}（{}）".format(
                "OK" if uid else "未登录", account.get("nickname") or uid or "无 Cookie"
            )
        )

        if not uid:
            lines.append("eapi 通道：跳过（没登录测不了）")
            yield event.plain_result("\n".join(lines))
            return

        import eapi as _eapi  # 只用来读密钥指纹，确认实现加载正常

        eapi_ok = False
        detail = ""
        try:
            # 拿一个不存在的房间做心跳：能走到业务层错误说明「登录 + 加密」都通了
            await self.client.eapi(
                "listen/together/heartbeat",
                {"roomId": "0", "songId": 0, "playStatus": "PLAY", "progress": 0},
            )
            eapi_ok = True
            detail = "服务端接受了请求"
        except NcmAuthRequired as exc:
            detail = "Cookie 无 MUSIC_U：{}".format(exc)
        except NcmError as exc:
            text = str(exc)
            eapi_ok = "301" not in text
            detail = text[:120]
        lines.append(
            "eapi 通道：{}（{}）".format("OK" if eapi_ok else "异常", detail)
        )
        lines.append("加密实现：AES-128-ECB / key={}".format(_eapi.EAPI_KEY.decode()))
        lines.append(
            "客户端伪装：appver={} build={} osver={}".format(
                self.client.appver, self.client.versioncode, self.client.osver
            )
        )

        try:
            current = await self.engine.current_room()
        except NcmError as exc:
            current = {"inRoom": False, "roomId": "", "creatorId": ""}
            lines.append("房间状态：读取失败（{}）".format(exc))
        if current.get("inRoom"):
            host = str(current.get("creatorId") or "") == uid
            lines.append(
                "房间：{}  {}（房主ID {}）".format(
                    current["roomId"],
                    "你是房主 → 用 eapi 心跳维持" if host else "你是被邀请方",
                    current.get("creatorId") or "?",
                )
            )
        else:
            lines.append("房间：当前没有在房间里")
        lines.append(
            "本地房主状态：{}".format(
                "有（房间 {}）".format(self.engine.host_room_id)
                if self.engine.is_host
                else "无"
            )
        )
        yield event.plain_result("\n".join(lines))

    async def _tg_host_control(self, event: AstrMessageEvent, sub: str, tail: str):
        """房主模式下的播放类指令，全部走 eapi 通道。"""
        deny = self._deny_write(event)
        if deny:
            yield event.plain_result(deny)
            return
        engine = self.engine

        if sub in ("pause", "resume"):
            snapshot = await engine.host_set_playing(sub == "resume")
            await self._persist_host()
            yield event.plain_result(render.fmt_snapshot(snapshot))
            return

        if sub == "seek":
            seconds = tail.strip()
            if not re.fullmatch(r"\d{1,4}", seconds):
                yield event.plain_result("用法：/一起听 快进 秒数")
                return
            snapshot = await engine.host_seek(float(seconds))
            yield event.plain_result(render.fmt_snapshot(snapshot))
            return

        if sub in ("next", "prev"):
            snapshot = await engine.host_step(sub == "next")
            await self._persist_host()
            yield event.plain_result(render.fmt_snapshot(snapshot))
            return

        # add / goto
        song, candidates = await self._song_from_query(tail)
        if not song:
            if candidates:
                yield event.plain_result(
                    render.fmt_candidates(candidates, note=getattr(self, "_last_note", ""))
                )
            else:
                yield event.plain_result("没搜到「{}」，换个写法或直接发歌曲ID。".format(tail))
            return
        before = await engine.snapshot(engine.host_room_id)
        already = str(song["id"]) in (before.get("ids") or [])
        snapshot = await engine.host_set_song(song["id"], int(song.get("duration") or 0))
        await self._persist_host()
        prefix = "已切到" if already else "已加进房间并切到"
        warn = await self._playable_warning(song)
        yield event.plain_result(
            "{}{}：{} — {}\n\n{}".format(
                warn, prefix, song["name"], artist_text(song), render.fmt_snapshot(snapshot)
            )
        )

    async def _playable_warning(self, song: Dict[str, Any]) -> str:
        """VIP / 无版权 / 下架的歌在房间里能切过去，但对方手机不会出声，提前说清楚。"""
        try:
            url = await self.client.song_url(str(song["id"]))
        except Exception:
            return ""
        if url:
            return ""
        fee = song.get("fee")
        if fee in (1, 4):
            return "⚠️ 这首是 VIP/付费曲，对方手机很可能只显示不放声音。\n\n"
        return "⚠️ 这首拿不到音源（无版权或已下架），对方手机不会有声音。\n\n"

    async def _tg_invite(self, event: AstrMessageEvent, tail: str):
        acceptor = tail.strip()
        if not acceptor.isdigit():
            yield event.plain_result("用法：/一起听 邀请 对方网易云用户ID")
            return
        room_id = await self._room()
        result = await self.client.together_invite(room_id, acceptor)
        if result["success"]:
            yield event.plain_result(
                "已向 {} 发送一起听邀请（房间 {}）。让对方在网易云里点接受。".format(
                    acceptor, room_id
                )
            )
        else:
            lines = ["原生邀请没发出去（房间可能不是本账号建的）。"]
            if self.engine.is_host and self.engine.host_room_id == str(room_id):
                lines = [
                    "这个房间是本账号建的，直接把这个链接发对方，手机点开就能进：",
                    self.engine.host_links()["official"],
                    "",
                    "（原生邀请卡片对自建房有时不生效，链接最稳。）",
                ]
            else:
                lines.append("先「/一起听 建房」把房间建起来，再邀请。")
            yield event.plain_result("\n".join(lines))

    # ------------------------------------------------------------------ #
    # 房间 / 歌曲解析
    # ------------------------------------------------------------------ #
    async def _snapshot_with_presence(
        self, room_id: str = ""
    ) -> Dict[str, Any]:
        """快照 + 成员表。

        `playlist/get` 里没有房间成员，只有 `status/get` 才有。不合并的话
        状态卡片会对着真实的两个人说「就我一个人在房间里」。
        """
        room_id = room_id or await self._room()
        if not room_id:
            return {}
        snapshot = await self.engine.snapshot(room_id)
        try:
            presence = await self.engine.presence(snapshot)
        except Exception:
            presence = {}
        if presence:
            for key in ("together", "partner", "partnerId", "memberCount", "users",
                        "roomStatus", "connected", "anotherFollowStatus"):
                if presence.get(key) not in (None, "", [], {}):
                    snapshot[key] = presence.get(key)
            snapshot["together"] = bool(presence.get("partner"))
        partner = snapshot.get("partner") or {}
        if partner and not partner.get("nickname"):
            uid = str(partner.get("userId") or snapshot.get("partnerId") or "")
            try:
                nick = await self.client.user_nickname(uid)
            except Exception:
                nick = ""
            if nick:
                partner = dict(partner)
                partner["nickname"] = nick
                snapshot["partner"] = partner
        return snapshot

    async def _room(self, explicit: str = "") -> str:
        explicit = (explicit or "").strip()
        if explicit and re.fullmatch(r"[A-Za-z0-9_\-]{4,80}", explicit):
            self._room_id = explicit
            await self._kv_set("room_id", explicit)
            return explicit
        if self.engine.is_host:
            return self.engine.host_room_id
        if self._room_id:
            return self._room_id
        stored = str(await self._kv_get("room_id", "") or "")
        if stored:
            self._room_id = stored
            return stored
        current = None
        try:
            current = await self.engine.current_room()
        except NcmAuthRequired:
            raise TogetherError(
                "还没登录，也没有记录过房间号。\n"
                "先 /ncm cookie MUSIC_U=…; __csrf=…（或 /ncm 扫码），"
                "再 /一起听 加入 房间号 邀请人ID。"
            )
        if current["inRoom"]:
            self._room_id = current["roomId"]
            await self._kv_set("room_id", current["roomId"])
            return current["roomId"]
        raise TogetherError(
            "还没有房间：先「/一起听 加入 房间号 邀请人ID」，或确认手机端房间还在。"
        )

    async def _song_from_query(
        self, query: str
    ) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]]]:
        query = (query or "").strip()
        if not query:
            return None, []
        if query.isdigit():
            song = await self.client.song_info(query)
            return song, ([song] if song else [])
        songs = await self.client.search_songs(query, limit=int(self._c("max_search", 8) or 8))
        # 把「晴天 周杰伦」拆成歌名 + 歌手，点名的歌手优先
        parts = query.split()
        artist_hint = parts[-1] if len(parts) > 1 else ""
        name_hint = " ".join(parts[:-1]) if len(parts) > 1 else query
        ranked = rank_songs(songs, name_hint, artist_hint)
        song, candidates = pick_song(ranked, name_hint, artist_hint)
        self._last_note = ""
        if song and artist_hint and not artist_matches(song, artist_hint):
            song = None
        if song:
            return song, (candidates or ranked[:5])
        # 没命中：如果点了歌手名却一个都不是他唱的，直接说明白
        same_artist = [
            s for s in ranked
            if artist_hint and any(artist_hint.lower() in str(a).lower() for a in (s.get("artists") or []))
        ]
        if artist_hint and not same_artist:
            honest = [s for s in ranked if name_hint.lower() in str(s.get("name") or "").lower()][:5]
            covers = sum(1 for s in honest if is_probable_cover(s))
            self._last_note = (
                "搜不到「{}」本人的版本——搜索结果里全是别人的翻唱/改编（{} 个）。\n"
                "原版多半是 VIP 曲，接口不给。要听就只能从下面挑，或者直接把原版歌曲 ID 发我。"
                .format(artist_hint, covers or len(honest))
            )
            return None, (honest or ranked[:5])
        top = candidates or ranked[:5]
        # 一首都没自动选中时，把原因说清楚：多半是原版拿不到，只剩别人的版本
        if top and all(is_probable_cover(s) or s.get("ocType") not in (1,) for s in top):
            self._last_note = (
                "只搜到别人上传/翻唱的版本，原版接口不给（多半是 VIP 曲）。"
                "要听就只能从下面挑，或者把原版歌曲 ID 发我。"
            )
        return None, top

    # ------------------------------------------------------------------ #
    # 订阅播报
    # ------------------------------------------------------------------ #
    async def _watchers(self) -> List[str]:
        value = await self._kv_get("watchers", [])
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except Exception:
                return []
        return [str(v) for v in value] if isinstance(value, list) else []

    async def _add_watcher(self, event: AstrMessageEvent) -> None:
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        if not umo:
            return
        watchers = await self._watchers()
        if umo not in watchers:
            watchers.append(umo)
            await self._kv_set("watchers", watchers)

    async def _remove_watcher(self, event: AstrMessageEvent) -> None:
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        watchers = [w for w in await self._watchers() if w != umo]
        await self._kv_set("watchers", watchers)

    async def _watch_loop(self) -> None:
        interval = max(15, int(self._c("auto_watch_interval", 25) or 25))
        # 客人端单独用一个更短的节拍：回执 + 拉状态，逼近实时
        guest_interval = max(5, int(self._c("guest_report_interval", 8) or 8))
        last_auth_check = 0.0
        while True:
            try:
                # 客人端的节拍更短：房产每轮都要回执，状态才跟得上
                tick = guest_interval if (self.client.logged_in and not self.engine.is_host) else interval
                await asyncio.sleep(tick)
                # 每轮顺手把「房主真实播放记录」落盘，重启后不会退化成只看我自己的命令
                try:
                    await self._kv_set("ncm_host_state", self.engine.export_state())
                except Exception:
                    pass
                # 每 30 分钟探一次登录态：Cookie 掉了要主动喊人，别等用户来问才炸
                if time.time() - last_auth_check > 1800:
                    last_auth_check = time.time()
                    if self.client.logged_in:
                        try:
                            account = await self.client.account()
                            if not account.get("loggedIn"):
                                await self._push_text(
                                    "⚠️ 网易云登录已失效（Cookie 过期）。\n"
                                    "发「/ncm 扫码」重新登一次，一起听就恢复了。"
                                )
                        except Exception:
                            pass
                    continue
                if not self.client.logged_in:
                    continue
                # 房间被服务端结束了：按配置自动重建，并把新链接推给订阅者
                if self.engine.host_lost:
                    if self._c("auto_recreate_room", True):
                        try:
                            info = await self.engine.host_create()
                            self._room_id = info["roomId"]
                            await self._kv_set("room_id", info["roomId"])
                            await self._persist_host()
                            await self._kv_set("last_song", "")
                            await self._kv_set("last_partner", "")
                            await self._push_text(
                                "🔄 上一个房间被服务端结束了，已重建：\n{}\n\n"
                                "点这个链接进新房间：\n{}".format(
                                    info["roomId"], info["links"]["official"]
                                )
                            )
                            logger.info(
                                "[netease] 房间失效，已自动重建 {}".format(info["roomId"])
                            )
                        except Exception as exc:
                            logger.warning("[netease] 自动重建房间失败: %s", exc)
                    continue
                room_id = self._room_id or str(await self._kv_get("room_id", "") or "")
                # 快到 30 分钟上限了，提前两分钟打个招呼，别让对方一脸问号被踢
                if self.engine.is_host and self.engine.take_rotation_warning(150):
                    await self._push_text(
                        "⏳ 一起听房间快满 30 分钟了（网易云的硬上限，续不了）。\n"
                        "我先提醒一声，到点会自动发一条新链接，点进来歌接着放，不用重新点歌。"
                    )
                # 引擎自己在 28 分钟时换过房：把新链接补发出来
                rotation = self.engine.take_rotation()
                if rotation:
                    self._room_id = rotation["roomId"]
                    await self._kv_set("room_id", rotation["roomId"])
                    await self._persist_host()
                    await self._kv_set("last_song", "")
                    await self._kv_set("last_partner", "")
                    await self._push_text(
                        "⏳ 房间到 30 分钟上限了（服务端硬限制），已自动换新：\n{}\n\n"
                        "点新链接进来，歌接着放：\n{}".format(
                            rotation["roomId"], rotation["links"]["official"]
                        )
                    )
                    room_id = rotation["roomId"]
                if not room_id:
                    continue
                snapshot = await self.engine.snapshot(room_id)
                song_id = str(snapshot.get("songId") or "")
                if not song_id:
                    # 房间空了：可能是对方退出/解散，也可能是刚建还没加歌。
                    # 歌单也是 0 首 + 没有播放命令，就是真没了——别一直对着空气回执，
                    # 那样每 8 秒往一个死房间发一条命令，日志全是假的。
                    if not snapshot.get("ids") and not (snapshot.get("playCmd") or {}).get("song"):
                        if getattr(self, "_dead_room", "") != str(room_id):
                            self._dead_room = str(room_id)
                            self._room_id = ""
                            await self._kv_set("room_id", "")
                            self._ctx_cache = None
                            await self._push_text(
                                "一起听房间已经结束了（对方退出或被解散），我这边的记录清掉了。"
                            )
                    continue
                # 被邀请方（我是客人）必须像真实客户端那样定期回执，
                # 否则服务端认为这一端掉线：房主收不到我的命令，我也拿不到新房主的命令。
                if not self.engine.is_host:
                    try:
                        sent = await self.engine.guest_report(room_id, snapshot)
                        if sent and not getattr(self, "_report_logged", False):
                            self._report_logged = True
                            logger.info(
                                "[netease] 已开始以被邀请方身份回执（每 %ss 一次）",
                                guest_interval,
                            )
                    except Exception:
                        pass
                # 房主模式下顺带看看有没有人进来 / 退出
                if self.engine.is_host:
                    try:
                        presence = await self.engine.presence(snapshot)
                        who = str((presence.get("partner") or {}).get("userId") or "")
                        prev = str(await self._kv_get("last_partner", "") or "")
                        if who != prev:
                            await self._kv_set("last_partner", who)
                            name = (presence.get("partner") or {}).get("nickname") or who or "对方"
                            if who:
                                await self._push_text("👥 {} 进来一起听了".format(name))
                            elif prev:
                                await self._push_text("👋 对方离开了房间，我一个人守着")
                    except Exception:
                        pass
                last = str(await self._kv_get("last_song", "") or "")
                if song_id == last:
                    continue
                await self._kv_set("last_song", song_id)
                await self._push_watchers(snapshot)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("[netease] 轮询跳过：%s", exc)

    async def _push_text(self, text: str) -> None:
        """给所有订阅者推一句纯文本（进房 / 离房 / 提醒用）。"""
        watchers = await self._watchers()
        if not watchers or MessageChain is None or Plain is None:
            return
        for umo in watchers:
            try:
                await self.context.send_message(umo, MessageChain([Plain(text)]))
            except Exception as exc:  # pragma: no cover
                logger.debug("[netease] 推送 %s 失败：%s", umo, exc)

    async def _push_watchers(self, snapshot: Dict[str, Any]) -> None:
        watchers = await self._watchers()
        if not watchers or MessageChain is None or Plain is None:
            return
        song = snapshot.get("song") or {}
        lines = [
            "🎧 换歌了：{} — {}".format(
                song.get("name") or snapshot.get("songId"), artist_text(song)
            )
        ]
        # 从换歌那一刻的真实位置取歌词：机器人可能在歌放到一半才醒过来，
        # 或者这首歌是对方在手机上点的，从头开始取就会推错句。
        position = float(snapshot.get("elapsed") or 0.0)
        try:
            timeline = await self.engine.lyric_timeline(str(snapshot.get("songId")))
            window = lyric_window(timeline, position, span=2)
            if window:
                current = next((w for w in window if w.get("current")), window[0])
                lines.append("「{}」".format(current.get("text") or ""))
        except Exception:
            pass
        text = "\n".join(lines)
        for umo in watchers:
            try:
                await self.context.send_message(umo, MessageChain([Plain(text)]))
            except Exception as exc:  # pragma: no cover
                logger.debug("[netease] 推送 %s 失败：%s", umo, exc)

    # ------------------------------------------------------------------ #
    # LLM tools（大模型在对话里自己调）
    # ------------------------------------------------------------------ #
    def _llm_enabled(self) -> bool:
        return bool(self._c("enable_llm_tools", True))

    async def _collect_tool(self, agen) -> str:
        """把工具生成器 yield 出来的文本收成一段，返回给 LLM。

        AstrBot 对「yield 了东西但没 return」的工具会直接结束整轮 Agent Loop，
        模型拿不到数据；所以这里统一走「返回字符串」。
        """
        parts = []
        try:
            async for res in agen:
                chain = getattr(res, "chain", None) or []
                chunk = "".join(
                    str(getattr(c, "text", "") or "") for c in chain
                ).strip()
                if not chunk:  # 兼容只有 payload 的结果对象（测试桩/旧版本）
                    payload = getattr(res, "payload", None)
                    if isinstance(payload, str):
                        chunk = payload.strip()
                if chunk:
                    parts.append(chunk)
        except Exception as exc:  # 工具内部已兜底，这里只防漏网
            parts.append("执行失败：{}".format(exc))
        return "\n\n".join(parts) if parts else "（没有内容）"

    async def _gen_tool_search_music(self, event: AstrMessageEvent, keyword: str):
        """在网易云音乐搜索歌曲，返回候选列表（含歌曲 ID）。用户想听歌、问某首歌、找歌时使用。

        Args:
            keyword(string): 歌名，最好带上歌手，例如「晴天 周杰伦」
        """
        if not self._llm_enabled():
            yield event.plain_result("网易云工具未启用。")
            return
        try:
            songs = await self.client.search_songs(keyword, limit=int(self._c("max_search", 8) or 8))
        except NcmError as exc:
            yield event.plain_result("搜索失败：{}".format(exc))
            return
        if not songs:
            yield event.plain_result("没搜到：{}".format(keyword))
            return
        yield event.plain_result(render.fmt_song_list(songs, "「{}」结果：".format(keyword)))

    async def _gen_tool_lyric(self, event: AstrMessageEvent, keyword: str):
        """查询某首歌的歌词。用户问歌词、问某句歌词出自哪首歌时使用。

        Args:
            keyword(string): 歌名或纯数字歌曲 ID
        """
        if not self._llm_enabled():
            yield event.plain_result("网易云工具未启用。")
            return
        try:
            song, candidates = await self._song_from_query(keyword)
        except NcmError as exc:
            yield event.plain_result("查询失败：{}".format(exc))
            return
        if not song:
            yield event.plain_result(
                render.fmt_candidates(candidates, keyword, getattr(self, "_last_note", "")) if candidates else "没找到：" + keyword
            )
            return
        data = await self.client.lyric(song["id"])
        timeline = parse_lrc(data.get("lyric") or "")
        title = "{} — {}（ID {}）".format(song["name"], artist_text(song), song["id"])
        if timeline:
            yield event.plain_result(
                render.fmt_lyric_window(lyric_window(timeline, 0.0, span=12), title, hint=False)
            )
        else:
            yield event.plain_result(
                render.clip(title + "\n" + ((data.get("lyric") or "").strip() or "（无歌词）"))
            )

    async def _gen_tool_together_now(self, event: AstrMessageEvent):
        """查看一起听房间当前在放什么歌、播放到第几秒、列表第几首。用户问「现在听什么」「在放什么」「放到哪了」「谁在听」时用这个。返回的文本请原样转述，不要把「我点的歌」说成「正在放」。"""
        if not self._llm_enabled():
            yield event.plain_result("网易云工具未启用。")
            return
        try:
            room_id = await self._room()
            snapshot = await self.engine.snapshot(room_id)
            try:
                extra = await self.engine.presence(snapshot)
                if extra:
                    snapshot = dict(snapshot)
                    snapshot.update(
                        {k: v for k, v in extra.items() if v not in (None, "", [], {})}
                    )
            except Exception:
                pass
        except (TogetherError, NcmError) as exc:
            yield event.plain_result(str(exc))
            return
        yield event.plain_result(render.fmt_snapshot(snapshot))

    async def _gen_tool_login_qr(self, event: AstrMessageEvent):
        """发一张网易云扫码登录的二维码到当前会话。用户说「给我发个登录」「重新登录」「扫码登录」时用这个。"""
        if not self._is_admin(event):
            yield event.plain_result("扫码登录只有管理员能做。")
            return
        now = time.time()
        alive = getattr(self, "_qr", None) or {}
        # 90 秒内刚发过一张还没过期的：别再造新的。
        # 踩过：主人连着说几句话，每一轮都塞一张新二维码，手机扫哪张都不知道。
        if alive and now - float(alive.get("ts") or 0) < 90 and alive.get("path"):
            try:
                if MessageChain is not None and Image is not None:
                    await self.context.send_message(
                        event.unified_msg_origin,
                        MessageChain([Image.fromFileSystem(alive["path"])]),
                    )
                    yield event.plain_result(
                        "还是刚才那张二维码，{}秒内都有效，直接扫它。".format(
                            int(90 - (now - float(alive.get("ts") or 0)))
                        )
                    )
                    return
            except Exception:
                pass
        try:
            info = await self.client.qrcode_create()
        except NcmError as exc:
            yield event.plain_result("生成二维码失败：{}".format(exc))
            return
        path = self._make_qr_image(info["url"])
        umo = event.unified_msg_origin
        sent = False
        if path:
            try:
                if MessageChain is not None and Image is not None:
                    await self.context.send_message(
                        umo, MessageChain([Image.fromFileSystem(path)])
                    )
                    sent = True
            except Exception as exc:
                logger.warning("[netease] 二维码发送失败: %s", exc)
        if not sent:
            yield event.plain_result(
                "二维码图片没发出去，用网易云 App 打开这个链接确认登录：\n" + info["url"]
            )
            return
        # 扫码是异步的：这里立刻返回，后台盯着结果，成功/过期都主动说一声
        self._qr = {"key": info["key"], "path": path, "ts": time.time(), "umo": umo}
        # 后台任务的异常必须被看到：上次就是日志里一句 TypeError 把轮询悄悄弄死了，
        # 表面上只是「扫了没反应」，查了半天。
        task = asyncio.create_task(self._qr_wait_and_notify(event, info, umo))

        def _report(t):
            try:
                exc = t.exception()
            except Exception:
                return
            if exc is not None:
                logger.error("[netease] 扫码轮询任务异常退出: %r", exc)

        task.add_done_callback(_report)
        yield event.plain_result("二维码发过去了，用网易云 App 扫一下，扫完我告诉你结果。")

    async def _qr_wait_and_notify(self, event, info, umo: str) -> None:
        deadline = time.time() + float(self._c("qr_timeout", 180) or 180)
        last = ""
        while time.time() < deadline:
            await asyncio.sleep(3)
            try:
                result = await self.client.qrcode_check(info["key"])
            except Exception as exc:
                logger.debug("[netease] 扫码轮询出错: %s", exc)
                continue
            code = result.get("code")
            if code != last:
                # 注意：插件里的 logger 是 stdlib logging，占位符必须 %s。
                # 之前写成 {} 直接 TypeError，把整个轮询任务炸掉，扫码永远检测不到。
                logger.info(
                    "[netease] 扫码状态: %s %s (cookie 里有 MUSIC_U: %s)",
                    code,
                    result.get("message"),
                    "MUSIC_U" in (self.client.cookie or ""),
                )
            if code == 803:
                # 关键：803 只代表「手机点了确认」，Cookie 有没有落到客户端要自己验。
                # 拿不到 MUSIC_U 就等于没登录，这时候必须说清楚，别再发二维码糊过去。
                self.client.reset_session()
                await self._persist_cookie()
                account = await self.client.account()
                if not account.get("loggedIn"):
                    await self._say_in(
                        umo,
                        "扫码被确认了，但 Cookie 没拿到（服务端没回 MUSIC_U）。"
                        "这次登录没成，换个方式：发我「/ncm cookie MUSIC_U=…; __csrf=…」最稳。",
                    )
                    self._qr = None
                    return
                self._qr = None
                await self._say_in(
                    umo,
                    "扫码登录成功：{}（ID {}）".format(
                        account.get("nickname") or result.get("nickname") or "",
                        account.get("userId") or "",
                    ),
                )
                return
            if code in (800, 801, 802) and str(code) != last:
                last = str(code)
        self._qr = None
        await self._say_in(umo, "二维码过期了，要再登一次就说「发我登录二维码」。")

    async def _say_in(self, umo: str, text: str) -> None:
        """往指定会话直接说一句（后台任务用，不能靠 event 回话）。"""
        try:
            if MessageChain is None or Plain is None:
                return
            await self.context.send_message(umo, MessageChain([Plain(text)]))
        except Exception as exc:
            logger.debug("[netease] 推送 %s 失败：%s", umo, exc)

    async def _gen_tool_logout(self, event: AstrMessageEvent):
        """退出网易云账号（清掉本地 Cookie）。用户说「账号退出」「登出网易云」「重新登录先登出」时用这个。"""
        if not self._is_admin(event):
            yield event.plain_result("登出只有管理员能做。")
            return
        await self._kv_set("cookie", "")
        await self._kv_set("cookie_cleared", True)
        try:
            self.client.set_cookie("")
            self.client.reset_session()
        except Exception:
            pass
        self._ctx_cache = None
        yield event.plain_result(
            "已经登出：本地 Cookie 和配置里那份都停用了。要重新登就说「发我登录二维码」。"
        )

    async def _gen_tool_together_leave(self, event: AstrMessageEvent):
        """退出一 起听：结束共享房间，我这端立刻停止回执和播报。"""
        if not self._llm_enabled():
            yield event.plain_result("网易云工具未启用。")
            return
        deny = self._deny_write(event)
        if deny:
            yield event.plain_result(deny)
            return
        room = await self._room()
        if not room:
            yield event.plain_result("现在没在任何一起听房间里。")
            return
        was_host = self.engine.is_host
        try:
            await self.engine.leave(room)
        except (TogetherError, NcmError) as exc:
            yield event.plain_result("退出没成功：{}".format(exc))
            return
        self._room_id = ""
        await self._kv_set("room_id", "")
        self._ctx_cache = None
        self._last_action = {"action": "leave", "ts": time.time()}
        yield event.plain_result(
            "已退出一起听房间 {}{}。".format(
                room, "（房间是我建的，已经解散）" if was_host else ""
            )
        )

    async def _gen_tool_together_play(self, event: AstrMessageEvent, keyword: str):
        """房主可搜索并添加新歌，客人只能切换房间歌单中的歌曲。只有用户明确点歌时使用。

        用户说「切歌」「下一首」「上一首」「跳过」「暂停」「继续」时，绝对不要用本工具，
        改用 netease_together_control，否则会凭空搜出一首用户没提的歌。

        Args:
            keyword(string): 用户原话里出现的歌名，形如「歌名」或「歌名 歌手」。
                必须是用户真的说过的，不要自己想象或补全。
        """
        if not self._llm_enabled():
            yield event.plain_result("网易云工具未启用。")
            return
        deny = self._deny_write(event)
        if deny:
            yield event.plain_result(deny)
            return
        try:
            room = await self._room()
            in_room = await self.engine.find_in_room(room, keyword)
            if in_room:
                if self.engine.is_host:
                    snapshot = await self.engine.host_set_song(
                        in_room["id"], int(in_room.get("duration") or 0)
                    )
                    await self._persist_host()
                else:
                    snapshot = await self.engine.goto(
                        room, in_room["id"], allow_add=False
                    )
                yield event.plain_result(
                    "已切到 {} — {}\n{}".format(
                        in_room["name"],
                        "、".join(in_room.get("artists") or []),
                        render.fmt_snapshot(snapshot),
                    )
                )
                return
            if not self.engine.is_host:
                yield event.plain_result(
                    "客人模式只能切换房间已有歌曲，列表里没找到「{}」。\n"
                    "发「/一起听 房间」查看列表，或让房主添加这首歌。".format(keyword)
                )
                return
            song, candidates = await self._song_from_query(keyword)
            if not song:
                yield event.plain_result(
                    render.fmt_candidates(candidates, keyword, getattr(self, "_last_note", "")) if candidates else "没找到：" + keyword
                )
                return
            snapshot = await self.engine.host_set_song(
                song["id"], int(song.get("duration") or 0)
            )
            await self._persist_host()
        except (TogetherError, NcmError) as exc:
            yield event.plain_result("一起听失败：{}".format(exc))
            return
        yield event.plain_result(
            "已切到 {} — {}\n{}".format(
                song["name"], artist_text(song), render.fmt_snapshot(snapshot)
            )
        )

    async def _gen_tool_together_queue(
        self, event: AstrMessageEvent, keyword: str, when: str = "next"
    ):
        """把一首歌排进一起听的队列。用户说「下一首放…」「把…加到一起听列表」「排一首…」时用。

        想让这首歌马上响就用 netease_together_play_song；这个方法只排队，不切歌。

        Args:
            keyword(string): 歌名，可带歌手，例如「晴天 周杰伦」；也可以直接给歌曲 ID 或网易云链接
            when(string): next=插到下一首（默认），end=放到列表最后
        """
        if not self._llm_enabled():
            yield event.plain_result("网易云工具未启用。")
            return
        deny = self._deny_write(event)
        if deny:
            yield event.plain_result(deny)
            return
        if not self.engine.is_host:
            yield event.plain_result("客人模式只支持切换房间已有歌曲，排队和插播由房主操作。")
            return
        room = await self._room()
        if not room:
            yield event.plain_result("现在没在房间里，先建房或进房。")
            return
        if when not in ("next", "end"):
            when = "next"
        try:
            song = await self._resolve_song_arg(keyword)
        except (NcmError, TogetherError):
            song = None
        if not song:
            yield event.plain_result(
                "没解析出「{}」这首歌——搜索接口对部分歌手做了版权过滤，"
                "搜出来全是翻唱，我不会瞎排一首进去。\n"
                "把网易云分享链接或歌曲 ID 发我。".format(keyword.strip())
            )
            return
        sid = str(song["id"])
        try:
            snap = await self.engine.snapshot(room)
            ids = [str(x) for x in (snap.get("ids") or [])]
            if sid in ids:
                if when == "end":
                    yield event.plain_result(
                        "「{} — {}」已经在房间里了（第 {} 首）。".format(
                            song.get("name"), artist_text(song), ids.index(sid) + 1
                        )
                    )
                    return
            else:
                # 先试着直接插：REPLACE 是全量覆盖，不依赖 ADD 那个被封的接口
                cur = int(snap.get("index") or 0)
                pos = 0 if when == "end" else cur + 2
                await self.engine.list_edit(
                    room, "insert", song_id=sid, position=(len(ids) + 1 if when == "end" else pos)
                )
                fresh = await self.engine.snapshot(room)
                if sid not in [str(x) for x in (fresh.get("ids") or [])]:
                    # 退回到 ADD 通道试试
                    await self.engine.ensure_in_playlist(room, sid)
                    fresh = await self.engine.snapshot(room)
                ids = [str(x) for x in (fresh.get("ids") or [])]
                if sid not in ids:
                    yield event.plain_result(
                        "这首没能排进房间歌单（服务端没接受）。你在手机的一起听里手动加一下，"
                        "加进来之后我就能切。"
                    )
                    return
                snap = fresh
            ids = [str(x) for x in (snap.get("ids") or [])]
            pos_txt = "第 {} 首".format(ids.index(sid) + 1) if sid in ids else "队列里"
            where = "下一首" if when == "next" else "列表最后"
            yield event.plain_result(
                "排好了：「{} — {}」在{}（{}{}）。".format(
                    song.get("name"),
                    artist_text(song),
                    where,
                    pos_txt,
                    "，播放中" if str(snap.get("songId")) == sid else "",
                )
            )
        except (TogetherError, NcmError) as exc:
            yield event.plain_result("排队列失败：{}".format(exc))

    async def _gen_tool_together_control(self, event: AstrMessageEvent, command: str, seconds: int = 0):
        """控制一起听房间的播放：切歌、暂停、继续、快进。用户说「切歌」「切下一首」「下一首」「上一首」「跳过这首」「暂停」「继续放」「快进到 90 秒」时用这个，不要用 netease_together_play_song。

        Args:
            command(string): pause / resume / next / prev / seek 之一
            seconds(number): 仅 seek 时使用，跳到第几秒
        """
        if not self._llm_enabled():
            yield event.plain_result("网易云工具未启用。")
            return
        if not self._llm_enabled():
            yield event.plain_result("网易云工具未启用。")
            return
        done = getattr(event, "_ncm_executed", None)
        if done:
            snap = done.get("snapshot") or {}
            name = ((snap.get("song") or {}).get("name") or "")
            yield event.plain_result(
                "这一轮已经执行过（{act}），不用再发一次。{extra}".format(
                    act=done.get("action"),
                    extra=("现在这首：《{}》。".format(name) if name and not snap.get("hostUnknown") else "状态见上一条。"),
                )
            )
            return
        deny = self._deny_write(event)
        if deny:
            yield event.plain_result(deny)
            return
        command = (command or "").strip().lower()
        try:
            room_id = await self._room()
            host = self.engine.is_host
            if command in ("pause", "暂停", "stop"):
                snapshot = (
                    await self.engine.host_set_playing(False)
                    if host
                    else await self.engine.set_playing(room_id, False)
                )
            elif command in ("resume", "play", "继续", "播放"):
                snapshot = (
                    await self.engine.host_set_playing(True)
                    if host
                    else await self.engine.set_playing(room_id, True)
                )
            elif command in ("next", "下一首"):
                snapshot = (
                    await self.engine.host_step(True)
                    if host
                    else await self.engine.step(room_id, True)
                )
            elif command in ("prev", "previous", "上一首"):
                snapshot = (
                    await self.engine.host_step(False)
                    if host
                    else await self.engine.step(room_id, False)
                )
            elif command in ("seek", "快进", "跳"):
                if not seconds or int(seconds) < 0:
                    yield event.plain_result("seek 需要带上秒数，比如 seconds=90。")
                    return
                snapshot = (
                    await self.engine.host_seek(float(seconds))
                    if host
                    else await self.engine.seek(room_id, float(seconds))
                )
            else:
                yield event.plain_result(
                    "command 只能是 pause / resume / next / prev / seek。"
                )
                return
            if host:
                await self._persist_host()
        except (TogetherError, NcmError) as exc:
            yield event.plain_result("控制失败：{}".format(exc))
            return
        yield event.plain_result(render.fmt_snapshot(snapshot))

    async def _gen_tool_together_join(self, event: AstrMessageEvent, link: str = "", room_id: str = "", inviter_id: str = ""):
        """进入别人的一起听房间。用户发来一起听分享链接，或说「进我房间」「来我这儿一起听」时使用。

        Args:
            link(string): 完整的分享链接（最省事，房间号和邀请人 ID 会自动解析出来）
            room_id(string): 没有链接时可以只给房间号
            inviter_id(string): 房间号 + 邀请人网易云 ID
        """
        if not self._llm_enabled():
            yield event.plain_result("网易云工具未启用。")
            return
        parsed = parse_together_link(link) if link else None
        if parsed:
            room_id, inviter_id = parsed
        room_id = (room_id or "").strip()
        inviter_id = (inviter_id or "").strip()
        if not room_id or not inviter_id:
            yield event.plain_result(
                "需要完整的分享链接，或者同时给出房间号和邀请人 ID。"
            )
            return
        async for result in self._join_by_link(event, room_id, inviter_id):
            yield result

    async def _gen_tool_together_create(self, event: AstrMessageEvent, song: str = ""):
        """建一个一起听房间，返回分享链接。用户说「开个房间」「一起听歌吧」「我们听歌」时使用。

        Args:
            song(string): 可选，建房后立刻放的歌名，例如「晴天 周杰伦」
        """
        if not self._llm_enabled():
            yield event.plain_result("网易云工具未启用。")
            return
        deny = self._deny_write(event)
        if deny:
            yield event.plain_result(deny)
            return
        if self.engine.is_host:
            links = self.engine.host_links()
            owner = str(await self._kv_get("room_owner", "") or "")
            umo = str(getattr(event, "unified_msg_origin", "") or "")
            extra = ""
            if owner and umo and owner != umo:
                extra = (
                    "\n（这个房间是在另一个会话里建的。想在这个会话里独占，发「/一起听 接管」。）"
                )
            umo0 = str(getattr(event, "unified_msg_origin", "") or "")
            title0 = "一起听歌"
            try:
                snap0 = await self.engine.snapshot(self.engine.host_room_id)
                title0 = str((snap0.get("song") or {}).get("name") or title0)
            except Exception:
                pass
            card0 = await self._send_card(
                umo0,
                links["official"],
                title0,
                "点开进来一起听",
                self._self_uin(event),
                self._cover_of(snap0),
                self.engine.host_room_id,
            )
            yield event.plain_result(
                "房间已经开着了：{}\n{}{}".format(
                    self.engine.host_room_id,
                    "上面那张卡片点开就能进。" if card0 else "链接：" + links["official"],
                    extra,
                )
            )
            return
        try:
            info = await self.engine.host_create()
            self._room_id = info["roomId"]
            await self._kv_set("room_id", info["roomId"])
            await self._kv_set(
                "room_owner", str(getattr(event, "unified_msg_origin", "") or "")
            )
            await self._persist_host()
            note = ""
            if song:
                found, _ = await self._song_from_query(song)
                if found:
                    await self.engine.host_set_song(
                        found["id"], int(found.get("duration") or 0)
                    )
                    note = "\n第一首：{} — {}".format(found["name"], artist_text(found))
        except (TogetherError, NcmError) as exc:
            yield event.plain_result("建房失败：{}".format(exc))
            return
        # 建房必须顺手把邀请卡片推出去：模型走的是这条路，
        # 之前只在 /一起听 建房 里发卡片，所以用户「开个房间」永远只收到一条裸链接。
        song_title = "一起听歌"
        if song:
            song_title = song
        try:
            snap = await self.engine.snapshot(info["roomId"])
            song_title = str((snap.get("song") or {}).get("name") or song_title)
        except Exception:
            pass
        card_ok = await self._send_card(
            str(getattr(event, "unified_msg_origin", "") or ""),
            info["links"]["official"],
            song_title,
            "点开进来一起听",
            self._self_uin(event),
            self._cover_of(snap),
            info["roomId"],
        )
        if card_ok:
            yield event.plain_result(
                "🪄 房间开好了：{}{}\n\n上面那张卡片就是邀请，点开直接进房间。".format(
                    info["roomId"], note
                )
            )
        else:
            yield event.plain_result(
                "🪄 房间开好了：{}{}\n\n把链接发给对方，手机点开就能进来：\n{}".format(
                    info["roomId"], note, info["links"]["official"]
                )
            )

    async def _gen_tool_current_lyric(self, event: AstrMessageEvent):
        """读取一起听房间当前播放位置对应的歌词，并给出后面几句。用户问「唱到哪句了」时使用。"""
        if not self._llm_enabled():
            yield event.plain_result("网易云工具未启用。")
            return
        try:
            snapshot = await self.engine.current_lyric(await self._room())
        except (TogetherError, NcmError) as exc:
            yield event.plain_result(str(exc))
            return
        title = "🎧 {} · {}".format(
            (snapshot.get("song") or {}).get("name") or snapshot.get("songId"),
            render.fmt_clock(snapshot.get("elapsed")),
        )
        yield event.plain_result(
            render.fmt_lyric_window(snapshot.get("lyrics") or [], title)
        )


    async def _gen_tool_together_edit_list(
        self,
        event: AstrMessageEvent,
        action: str,
        song_id: str = "",
        position: int = 0,
        mode: str = "",
    ):
        """编辑一起听房间的歌单。用户说「把这首删了」「歌单清空」「把某首挪到第 3 个」「切随机播放」时使用。

        Args:
            action(string): remove / clear / move / mode 之一
            song_id(string): action 为 remove/move 时的歌曲 ID
            position(number): action 为 move 时的目标位置，从 1 开始
            mode(string): action 为 mode 时使用，random / order / single
        """
        if not self._llm_enabled():
            yield event.plain_result("网易云工具未启用。")
            return
        deny = self._deny_write(event)
        if deny:
            yield event.plain_result(deny)
            return
        action = (action or "").strip().lower()
        try:
            outcome = await self.engine.list_edit(
                await self._room(), action, song_id=song_id, position=position, mode=mode
            )
        except (TogetherError, NcmError) as exc:
            yield event.plain_result("改歌单失败：{}".format(exc))
            return
        ids = outcome.get("ids") or []
        if action in ("remove", "del", "删", "删除"):
            yield event.plain_result("删掉了，歌单还剩 {} 首。".format(len(ids)))
        elif action in ("clear", "清空"):
            yield event.plain_result("歌单清空了，你说放什么我就加回去。")
        elif action in ("move", "拖", "移动"):
            index = ids.index(song_id) + 1 if song_id in ids else "?"
            yield event.plain_result("挪到第 {} 位了，共 {} 首。".format(index, len(ids)))
        else:
            yield event.plain_result("播放模式换成 {} 了。".format(outcome.get("playMode")))


    @filter.llm_tool(name="netease_search_music")
    async def tool_search_music(self, event: AstrMessageEvent, keyword: str):
        """在网易云音乐搜索歌曲，返回候选列表（含歌曲 ID）。用户想听歌、问某首歌、找歌时使用。

        Args:
            keyword(string): 歌名，最好带上歌手，例如「晴天 周杰伦」
        """
        return await self._collect_tool(self._gen_tool_search_music(event, keyword))

    @filter.llm_tool(name="netease_get_lyric")
    async def tool_lyric(self, event: AstrMessageEvent, keyword: str):
        """查询某首歌的歌词。用户问歌词、问某句歌词出自哪首歌时使用。

        Args:
            keyword(string): 歌名或纯数字歌曲 ID
        """
        return await self._collect_tool(self._gen_tool_lyric(event, keyword))

    @filter.llm_tool(name="netease_together_now")
    async def tool_together_now(self, event: AstrMessageEvent):
        """查看一起听房间当前在放什么歌、播放到第几秒、列表第几首。用户问「现在听什么」「在放什么」「放到哪了」「谁在听」时用这个。返回的文本请原样转述，不要把「我点的歌」说成「正在放」。"""
        return await self._collect_tool(self._gen_tool_together_now(event))

    @filter.llm_tool(name="netease_login_qr")
    async def tool_login_qr(self, event: AstrMessageEvent):
        """发一张网易云扫码登录的二维码。用户说「给我发个登录」「重新登录」「扫码登录」「发我二维码」时用这个。

        发完之后就等后台推送结果（成功/过期会自己来消息），不要重复调用本工具，
        也不要建议用户手动去网页版抄 MUSIC_U。
        """
        return await self._collect_tool(self._gen_tool_login_qr(event))

    @filter.llm_tool(name="netease_logout")
    async def tool_logout(self, event: AstrMessageEvent):
        """退出网易云账号。用户说「账号退出」「登出网易云」「先登出再登」时用这个。"""
        return await self._collect_tool(self._gen_tool_logout(event))

    @filter.llm_tool(name="netease_together_leave")
    async def tool_together_leave(self, event: AstrMessageEvent):
        """退出一 起听房间。用户说「退出一起听」「离开房间」「不听了，退出去」「把一起听关了」时用这个。
        只是问问情况、想换个歌、想暂停，都不要用这个——那个用 netease_together_control。
        """
        return await self._collect_tool(self._gen_tool_together_leave(event))

    @filter.llm_tool(name="netease_together_play_song")
    async def tool_together_play(self, event: AstrMessageEvent, keyword: str):
        """在一 起听房间里加歌并切过去。用户说「放一首X」「换首歌」「加进房间」时使用。

        Args:
            keyword(string): 歌名，最好是「歌名 歌手」
        """
        return await self._collect_tool(self._gen_tool_together_play(event, keyword))

    @filter.llm_tool(name="netease_together_queue")
    async def tool_together_queue(
        self, event: AstrMessageEvent, keyword: str, when: str = "next"
    ):
        """把一首歌排进一起听队列（不立刻切歌）。用户说「下一首放…」「把…加到一起听」时用。

        Args:
            keyword(string): 歌名/歌曲 ID/网易云链接
            when(string): next=插到下一首（默认），end=放到最后
        """
        return await self._collect_tool(
            self._gen_tool_together_queue(event, keyword=keyword, when=when)
        )

    @filter.llm_tool(name="netease_together_control")
    async def tool_together_control(self, event: AstrMessageEvent, command: str, seconds: int = 0):
        """控制一起听房间的播放：切歌、暂停、继续、快进。用户说「切歌」「切下一首」「下一首」「上一首」「跳过这首」「暂停」「继续放」「快进到 90 秒」时用这个，不要用 netease_together_play_song。

        Args:
            command(string): pause / resume / next / prev / seek 之一
            seconds(number): 仅 seek 时使用，跳到第几秒
        """
        return await self._collect_tool(self._gen_tool_together_control(event, command=command, seconds=seconds))

    @filter.llm_tool(name="netease_together_join")
    async def tool_together_join(self, event: AstrMessageEvent, link: str = "", room_id: str = "", inviter_id: str = ""):
        """进入别人的一起听房间。用户发来一起听分享链接，或说「进我房间」「来我这儿一起听」时使用。

        Args:
            link(string): 完整的分享链接（最省事，房间号和邀请人 ID 会自动解析出来）
            room_id(string): 没有链接时可以只给房间号
            inviter_id(string): 房间号 + 邀请人网易云 ID
        """
        return await self._collect_tool(self._gen_tool_together_join(event, link=link, room_id=room_id, inviter_id=inviter_id))

    @filter.llm_tool(name="netease_together_create")
    async def tool_together_create(self, event: AstrMessageEvent, song: str = ""):
        """建一个一起听房间，返回分享链接。用户说「开个房间」「一起听歌吧」「我们听歌」时使用。

        Args:
            song(string): 可选，建房后立刻放的歌名，例如「晴天 周杰伦」
        """
        return await self._collect_tool(self._gen_tool_together_create(event, song=song))

    @filter.llm_tool(name="netease_together_current_lyric")
    async def tool_current_lyric(self, event: AstrMessageEvent):
        """读取一起听房间当前播放位置对应的歌词，并给出后面几句。用户问「唱到哪句了」时使用。"""
        return await self._collect_tool(self._gen_tool_current_lyric(event))

    @filter.llm_tool(name="netease_together_edit_list")
    async def tool_together_edit_list(self, event: AstrMessageEvent, action: str, song_id: str = "", position: int = 0, mode: str = "",):
        """编辑一起听房间的歌单。用户说「把这首删了」「歌单清空」「把某首挪到第 3 个」「切随机播放」时使用。

        Args:
            action(string): remove / clear / move / mode 之一
            song_id(string): action 为 remove/move 时的歌曲 ID
            position(number): action 为 move 时的目标位置，从 1 开始
            mode(string): action 为 mode 时使用，random / order / single
        """
        return await self._collect_tool(self._gen_tool_together_edit_list(event, action=action, song_id=song_id, position=position, mode=mode))

    # ------------------------------------------------------------------ #
    # 账号能力：歌单 / 推荐 / 历史 / 私信 / 评论 / 直链 / 喜欢 / 邀请
    # 全部走「生成器 + _collect_tool 返回字符串」，写操作用 _deny_write 限管理员
    # ------------------------------------------------------------------ #
    async def _gen_tool_playlists(self, event: AstrMessageEvent, limit: int = 20):
        """列出这个网易云账号下的歌单（含「我喜欢的音乐」）。用户说「我有哪些歌单」「我的收藏」时用。

        Args:
            limit(number): 最多返回几个，默认 20
        """
        if not self._llm_enabled():
            yield event.plain_result("网易云工具未启用。")
            return
        deny = self._deny_private_read(event)
        if deny:
            yield event.plain_result(deny)
            return
        try:
            items = await self.client.user_playlists(limit=int(limit or 20))
        except NcmError as exc:
            yield event.plain_result("读歌单失败：{}".format(exc))
            return
        if not items:
            yield event.plain_result("账号下没有歌单。")
            return
        lines = ["账号下的歌单："]
        for i, item in enumerate(items, 1):
            lines.append(
                "{}. {}（{} 首）ID {}".format(
                    i,
                    item.get("name") or "未命名",
                    item.get("count") or 0,
                    item.get("id"),
                )
            )
        yield event.plain_result(render.clip("\n".join(lines)))

    async def _gen_tool_playlist_songs(self, event: AstrMessageEvent, playlist_id: str, limit: int = 20):
        """看某个歌单里有什么歌。需要歌单 ID（先用 netease_my_playlists 查）。

        Args:
            playlist_id(string): 歌单 ID，纯数字
            limit(number): 最多返回几首，默认 20
        """
        if not self._llm_enabled():
            yield event.plain_result("网易云工具未启用。")
            return
        deny = self._deny_private_read(event)
        if deny:
            yield event.plain_result(deny)
            return
        try:
            data = await self.client.playlist_detail(str(playlist_id).strip())
        except NcmError as exc:
            yield event.plain_result("读歌单失败：{}".format(exc))
            return
        songs = data.get("songs") or []
        if not songs:
            yield event.plain_result("这个歌单是空的。")
            return
        picked = songs[: int(limit or 20)]
        lines = ["{}（共 {} 首，列前 {} 首）：".format(data.get("name") or "歌单", len(songs), len(picked))]
        for i, song in enumerate(picked, 1):
            lines.append("{}. {} — {}".format(i, song.get("name"), artist_text(song)))
        yield event.plain_result(render.clip("\n".join(lines)))

    async def _gen_tool_daily(self, event: AstrMessageEvent, limit: int = 10):
        """每日推荐。用户问「今天推荐什么」「有啥好听的」时用。

        Args:
            limit(number): 返回几首，默认 10
        """
        if not self._llm_enabled():
            yield event.plain_result("网易云工具未启用。")
            return
        deny = self._deny_private_read(event)
        if deny:
            yield event.plain_result(deny)
            return
        try:
            songs = await self.client.daily_recommend()
        except NcmError as exc:
            yield event.plain_result("取推荐失败：{}".format(exc))
            return
        if not songs:
            yield event.plain_result("今天没拿到推荐。")
            return
        picked = songs[: int(limit or 10)]
        lines = ["今日推荐："]
        for i, song in enumerate(picked, 1):
            reason = song.get("reason") or ""
            lines.append(
                "{}. {} — {}{}".format(
                    i, song.get("name"), artist_text(song),
                    ("（{}）".format(reason) if reason else ""),
                )
            )
        yield event.plain_result(render.clip("\n".join(lines)))

    async def _gen_tool_history(self, event: AstrMessageEvent, all_time: bool = False, limit: int = 10):
        """播放历史。用户问「我最近听什么」「刚才那首叫什么」时用。

        Args:
            all_time(boolean): true 取全部历史，false 只取最近
            limit(number): 返回几首，默认 10
        """
        if not self._llm_enabled():
            yield event.plain_result("网易云工具未启用。")
            return
        deny = self._deny_private_read(event)
        if deny:
            yield event.plain_result(deny)
            return
        try:
            songs = await self.client.play_history(all_time=bool(all_time), limit=int(limit or 10))
        except NcmError as exc:
            yield event.plain_result("读历史失败：{}".format(exc))
            return
        if not songs:
            yield event.plain_result("播放历史是空的。")
            return
        lines = ["最近听过："]
        for i, song in enumerate(songs, 1):
            count = song.get("playCount") or 0
            lines.append(
                "{}. {} — {}{}".format(
                    i, song.get("name"), artist_text(song),
                    ("（听了 {} 次）".format(count) if count and count > 1 else ""),
                )
            )
        yield event.plain_result(render.clip("\n".join(lines)))

    async def _gen_tool_private_threads(self, event: AstrMessageEvent, limit: int = 10):
        """私信会话列表：谁给我发过消息、还有几条没读。用户问「谁找我」「有没有私信」时用。

        Args:
            limit(number): 返回几个会话，默认 10
        """
        if not self._llm_enabled():
            yield event.plain_result("网易云工具未启用。")
            return
        deny = self._deny_private_read(event)
        if deny:
            yield event.plain_result(deny)
            return
        try:
            items = await self.client.private_threads(limit=int(limit or 10))
        except NcmError as exc:
            yield event.plain_result("读私信失败：{}".format(exc))
            return
        if not items:
            yield event.plain_result("没有私信。")
            return
        lines = ["私信会话："]
        for i, item in enumerate(items, 1):
            user = item.get("user") or {}
            nick = (
                user.get("nickname")
                or user.get("fromNickname")
                or user.get("toNickname")
                or ""
            )
            if not nick:
                # 会话结构里只有 ID，没有昵称；查一次并缓存，别在界面上露裸 ID
                uid = str(user.get("fromUserId") or user.get("toUserId") or user.get("id") or "")
                cache = getattr(self, "_nick_cache", None)
                if cache is None:
                    cache = self._nick_cache = {}
                if uid:
                    if uid not in cache:
                        try:
                            cache[uid] = await self.client.user_nickname(uid)
                        except Exception:
                            cache[uid] = ""
                    nick = cache.get(uid) or ""
            unread = user.get("newMsgCount") or 0
            lines.append(
                "{}. {}{}".format(
                    i,
                    nick or "（未知昵称）",
                    ("（{} 条未读）".format(unread) if unread else ""),
                )
            )
        yield event.plain_result(render.clip("\n".join(lines)))

    async def _gen_tool_private_history(self, event: AstrMessageEvent, user_id: str, limit: int = 10):
        """看和某个人的私信记录。一起听的邀请卡、「我们一起听了 X 分钟」也在这里。

        Args:
            user_id(string): 对方的网易云账号 ID，纯数字
            limit(number): 返回几条，默认 10
        """
        if not self._llm_enabled():
            yield event.plain_result("网易云工具未启用。")
            return
        deny = self._deny_private_read(event)
        if deny:
            yield event.plain_result(deny)
            return
        try:
            msgs = await self.client.private_history(str(user_id).strip(), limit=int(limit or 10))
        except NcmError as exc:
            yield event.plain_result("读私信失败：{}".format(exc))
            return
        if not msgs:
            yield event.plain_result("这段对话是空的。")
            return
        lines = ["和 {} 的私信（最近 {} 条）：".format(user_id, len(msgs))]
        for msg in msgs:
            who = "我" if str(msg.get("fromUserId")) not in ("", str(user_id)) else "对方"
            text = str(msg.get("msg") or msg.get("text") or "").strip()
            if not text:
                continue
            lines.append("{}：{}".format(who, text[:120]))
        yield event.plain_result(render.clip("\n".join(lines)))

    async def _gen_tool_comments(self, event: AstrMessageEvent, keyword: str, limit: int = 5):
        """看某首歌的热门评论。用户说「这歌评论怎么说」「看看热评」时用。

        Args:
            keyword(string): 歌名或歌曲 ID
            limit(number): 返回几条，默认 5
        """
        if not self._llm_enabled():
            yield event.plain_result("网易云工具未启用。")
            return
        try:
            song, _cand = await self._song_from_query(keyword)
        except NcmError as exc:
            yield event.plain_result("查询失败：{}".format(exc))
            return
        if not song:
            yield event.plain_result("没找到这首歌：{}".format(keyword))
            return
        try:
            data = await self.client.comments(song["id"], limit=int(limit or 5))
        except NcmError as exc:
            yield event.plain_result("读评论失败：{}".format(exc))
            return
        hot = (data.get("hot") or []) + (data.get("items") or [])
        if not hot:
            yield event.plain_result("这首歌还没有评论。")
            return
        lines = ["《{}》热评（共 {} 条）：".format(song.get("name"), data.get("total") or len(hot))]
        for i, item in enumerate(hot[: int(limit or 5)], 1):
            lines.append(
                "{}. {}（{} 赞）：{}".format(
                    i,
                    item.get("nickname") or "匿名",
                    item.get("liked") or 0,
                    str(item.get("content") or "").replace("\n", " ")[:150],
                )
            )
        yield event.plain_result(render.clip("\n".join(lines)))

    async def _gen_tool_song_url(self, event: AstrMessageEvent, keyword: str):
        """拿一首歌的播放直链。用户要下载链接、要分享链接时用。VIP/无版权会没有直链。

        Args:
            keyword(string): 歌名或歌曲 ID
        """
        if not self._llm_enabled():
            yield event.plain_result("网易云工具未启用。")
            return
        try:
            song, _cand = await self._song_from_query(keyword)
        except NcmError as exc:
            yield event.plain_result("查询失败：{}".format(exc))
            return
        if not song:
            yield event.plain_result("没找到这首歌：{}".format(keyword))
            return
        try:
            url = await self.client.song_url(song["id"])
        except NcmError as exc:
            yield event.plain_result("取直链失败：{}".format(exc))
            return
        if not url:
            yield event.plain_result(
                "《{}》没有可用直链（VIP 或无版权）。".format(song.get("name"))
            )
            return
        yield event.plain_result(
            "《{}》— {}\n{}".format(song.get("name"), artist_text(song), url)
        )

    async def _gen_tool_invite(self, event: AstrMessageEvent, acceptor_id: str = ""):
        """主动邀请某人一起听（会往对方私信里发一张邀请卡）。用户说「邀请我一起听」「把房间发给我」时用。

        Args:
            acceptor_id(string): 被邀请人的网易云账号 ID，纯数字；留空则用配置里的默认邀请人
        """
        if not self._llm_enabled():
            yield event.plain_result("网易云工具未启用。")
            return
        deny = self._deny_write(event)
        if deny:
            yield event.plain_result(deny)
            return
        room = await self._room()
        target = str(acceptor_id or self._c("invite_acceptor_id", "") or "").strip()
        if not target.isdigit():
            yield event.plain_result("要邀请谁？给我对方的网易云账号 ID（纯数字）。")
            return
        try:
            await self.client.together_invite(room, target)
        except (NcmError, TogetherError) as exc:
            yield event.plain_result("邀请失败：{}".format(exc))
            return
        yield event.plain_result("邀请卡已经发到 {} 的私信里了。".format(target))

    async def _gen_tool_send_private(self, event: AstrMessageEvent, user_id: str, content: str):
        """给某个网易云账号发私信。只有用户明确要求「发私信」「告诉他」时才用。

        Args:
            user_id(string): 对方账号 ID，纯数字
            content(string): 要发的内容，原样发送
        """
        if not self._llm_enabled():
            yield event.plain_result("网易云工具未启用。")
            return
        deny = self._deny_write(event)
        if deny:
            yield event.plain_result(deny)
            return
        target = str(user_id or "").strip()
        text = str(content or "").strip()
        if not target.isdigit() or not text:
            yield event.plain_result("用法：对方账号 ID + 要发的内容。")
            return
        try:
            await self.client.send_private_message(target, text)
        except NcmError as exc:
            yield event.plain_result("发送失败：{}".format(exc))
            return
        yield event.plain_result("已发给 {}。".format(target))

    async def _gen_tool_post_comment(self, event: AstrMessageEvent, keyword: str, content: str):
        """给某首歌发评论。只有用户明确要求「评论」「留言」时才用。

        Args:
            keyword(string): 歌名或歌曲 ID
            content(string): 评论内容，原样发送
        """
        if not self._llm_enabled():
            yield event.plain_result("网易云工具未启用。")
            return
        deny = self._deny_write(event)
        if deny:
            yield event.plain_result(deny)
            return
        text = str(content or "").strip()
        if not text:
            yield event.plain_result("评论内容不能为空。")
            return
        try:
            song, _cand = await self._song_from_query(keyword)
        except NcmError as exc:
            yield event.plain_result("查询失败：{}".format(exc))
            return
        if not song:
            yield event.plain_result("没找到这首歌：{}".format(keyword))
            return
        try:
            await self.client.post_comment(song["id"], text)
        except NcmError as exc:
            yield event.plain_result("发评论失败：{}".format(exc))
            return
        yield event.plain_result("评论发到《{}》下面了。".format(song.get("name")))

    async def _gen_tool_like(self, event: AstrMessageEvent, keyword: str, like: bool = True):
        """喜欢/取消喜欢一首歌。用户说「喜欢这首」「把我喜欢的点上」时用。

        Args:
            keyword(string): 歌名或歌曲 ID
            like(boolean): true 是喜欢，false 是取消喜欢
        """
        if not self._llm_enabled():
            yield event.plain_result("网易云工具未启用。")
            return
        deny = self._deny_write(event)
        if deny:
            yield event.plain_result(deny)
            return
        try:
            song, _cand = await self._song_from_query(keyword)
        except NcmError as exc:
            yield event.plain_result("查询失败：{}".format(exc))
            return
        if not song:
            yield event.plain_result("没找到这首歌：{}".format(keyword))
            return
        try:
            await self.client.like_song(song["id"], like=bool(like))
        except NcmError as exc:
            yield event.plain_result("操作失败：{}".format(exc))
            return
        yield event.plain_result(
            "{}了《{}》。".format("喜欢" if like else "取消喜欢", song.get("name"))
        )

    # ---- 包装器 ---- #
    @filter.llm_tool(name="netease_my_playlists")
    async def tool_playlists(self, event: AstrMessageEvent, limit: int = 20):
        """列出网易云账号下的歌单。用户问「我有哪些歌单」时用。

        Args:
            limit(number): 最多几个，默认 20
        """
        return await self._collect_tool(self._gen_tool_playlists(event, limit=limit))

    @filter.llm_tool(name="netease_playlist_songs")
    async def tool_playlist_songs(self, event: AstrMessageEvent, playlist_id: str, limit: int = 20):
        """看某个歌单里的歌。需要歌单 ID。

        Args:
            playlist_id(string): 歌单 ID，纯数字
            limit(number): 最多几首，默认 20
        """
        return await self._collect_tool(self._gen_tool_playlist_songs(event, playlist_id=playlist_id, limit=limit))

    # ------------------------------------------------------------------ #
    # 发现：热搜 / 榜单（纯读，不碰账号）
    # ------------------------------------------------------------------ #
    async def _gen_tool_hot(self, event: AstrMessageEvent, limit: int = 15):
        """网易云热搜榜。用户问「最近什么歌火」「热搜上有啥」时用。

        Args:
            limit(number): 返回几条，默认 15
        """
        if not self._llm_enabled():
            yield event.plain_result("网易云工具未启用。")
            return
        try:
            rows = await self.client.hot_search(limit)
        except NcmError as exc:
            yield event.plain_result("取热搜失败：{}".format(exc))
            return
        if not rows:
            yield event.plain_result("热搜榜现在拉不到内容。")
            return
        lines = ["🔥 网易云热搜"]
        for i, row in enumerate(rows, 1):
            heat = row.get("score") or 0
            try:
                heat_txt = "{:.1f}万".format(int(heat) / 10000) if heat else ""
            except Exception:
                heat_txt = ""
            lines.append(
                "{}. {}{}".format(
                    i, row.get("word"), ("  " + heat_txt if heat_txt else "")
                )
            )
        yield event.plain_result(render.clip("\n".join(lines)))

    async def _gen_tool_toplists(self, event: AstrMessageEvent):
        """网易云榜单列表（飙升榜、新歌榜、热歌榜、原创榜等）。用户问「有哪些榜」时用。"""
        if not self._llm_enabled():
            yield event.plain_result("网易云工具未启用。")
            return
        try:
            rows = await self.client.toplists()
        except NcmError as exc:
            yield event.plain_result("取榜单失败：{}".format(exc))
            return
        if not rows:
            yield event.plain_result("没拿到榜单列表。")
            return
        lines = ["📊 网易云榜单"]
        for i, row in enumerate(rows, 1):
            lines.append(
                "{}. {}（{}，{} 首）{}".format(
                    i,
                    row.get("name"),
                    row.get("freq") or "不定期",
                    row.get("count") or 0,
                    "  id=" + row.get("id") if row.get("id") else "",
                )
            )
        yield event.plain_result(render.clip("\n".join(lines)))

    async def _gen_tool_toplist_songs(
        self, event: AstrMessageEvent, name: str = "", list_id: str = "", limit: int = 10
    ):
        """看某个榜单里的歌。用户说「飙升榜前十」「新歌榜有什么」时用。

        Args:
            name(string): 榜单名，例如 飙升榜、新歌榜、热歌榜
            list_id(string): 榜单 ID，已知时可直接给
            limit(number): 几首，默认 10
        """
        if not self._llm_enabled():
            yield event.plain_result("网易云工具未启用。")
            return
        try:
            rows = await self.client.toplists()
        except NcmError as exc:
            yield event.plain_result("取榜单失败：{}".format(exc))
            return
        target = None
        if list_id.strip():
            target = next((r for r in rows if r.get("id") == list_id.strip()), None)
        if target is None and name.strip():
            key = name.strip().replace("榜", "")
            target = next((r for r in rows if key and key in r.get("name", "")), None)
        if target is None:
            names = "、".join(r.get("name", "") for r in rows[:8])
            yield event.plain_result("没找到这个榜单。现有的有：{}".format(names))
            return
        try:
            songs = await self.client.toplist_songs(target["id"], limit)
        except NcmError as exc:
            yield event.plain_result("取榜单歌曲失败：{}".format(exc))
            return
        lines = ["📊 {}（{}）".format(target["name"], target.get("freq") or "")]
        for i, song in enumerate(songs, 1):
            lines.append(
                "{}. {} — {}".format(i, song.get("name"), artist_text(song))
            )
        yield event.plain_result(render.clip("\n".join(lines)))

    # ------------------------------------------------------------------ #
    # 写操作：先报一遍，回「确认」才真改
    # ------------------------------------------------------------------ #
    def _pending_writes(self) -> Dict[str, Any]:
        box = getattr(self, "_write_pending", None)
        if box is None:
            box = {}
            self._write_pending = box
        return box

    def _set_pending(self, umo: str, kind: str, payload: Dict[str, Any], plan: str) -> None:
        self._pending_writes()[umo] = {
            "kind": kind,
            "payload": payload,
            "plan": plan,
            "ts": time.time(),
        }

    def _take_pending(self, umo: str, ttl: float = 180.0):
        item = self._pending_writes().pop(umo, None)
        if not item:
            return None
        if time.time() - float(item.get("ts") or 0) > ttl:
            return None
        return item

    async def _apply_pending(self, item: Dict[str, Any]) -> str:
        kind = item.get("kind")
        payload = item.get("payload") or {}
        if kind == "profile":
            profile = await self.client.update_profile(
                payload.get("nickname", ""), payload.get("signature", "")
            )
            bits = []
            if payload.get("nickname"):
                bits.append("昵称 → {}".format(profile.get("nickname")))
            if payload.get("signature"):
                bits.append("签名 → {}".format(profile.get("signature")))
            return "改好了：" + "，".join(bits)
        if kind == "playlist_create":
            created = await self.client.playlist_create(
                payload.get("name", ""), bool(payload.get("private"))
            )
            return "歌单建好了：{}（id {}）".format(created["name"], created["id"])
        if kind == "playlist_add":
            song = await self._resolve_song_arg(payload.get("query", ""))
            if not song:
                return "没解析出「{}」这首歌，没加。".format(payload.get("query"))
            await self.client.playlist_add_songs(payload.get("playlist_id"), [song["id"]])
            return "已经把「{} — {}」加进歌单了。".format(
                song.get("name"), artist_text(song)
            )
        return "这个操作已经失效了。"

    async def _gen_tool_set_profile(
        self, event: AstrMessageEvent, nickname: str = "", signature: str = ""
    ):
        """改网易云昵称或签名。用户说「把昵称改成…」「改个签名」时用。

        不会立刻执行：先报一遍要改成什么，用户回「确认」才真改。

        Args:
            nickname(string): 新昵称，不改就留空
            signature(string): 新签名，不改就留空
        """
        if not self._llm_enabled():
            yield event.plain_result("网易云工具未启用。")
            return
        deny = self._deny_write(event)
        if deny:
            yield event.plain_result(deny)
            return
        if not nickname.strip() and not signature.strip():
            yield event.plain_result("要改成什么呢？昵称或签名给我一个。")
            return
        try:
            current = await self.client.my_profile()
        except NcmError as exc:
            yield event.plain_result("读当前资料失败：{}".format(exc))
            return
        plan = ["要改的是："]
        if nickname.strip():
            plan.append("  昵称：{} → {}".format(current.get("nickname"), nickname.strip()))
        if signature.strip():
            plan.append("  签名：{} → {}".format(current.get("signature") or "(空)", signature.strip()))
        plan.append("")
        plan.append("回「确认」我就改，回别的就作废。")
        self._set_pending(
            str(getattr(event, "unified_msg_origin", "") or ""),
            "profile",
            {"nickname": nickname.strip(), "signature": signature.strip()},
            "\n".join(plan),
        )
        yield event.plain_result("\n".join(plan))

    async def _gen_tool_playlist_create(
        self, event: AstrMessageEvent, name: str = "", private: bool = False
    ):
        """新建一个网易云歌单。用户说「建个歌单叫…」时用。执行前需要确认。

        Args:
            name(string): 歌单名
            private(boolean): true 建私密歌单
        """
        if not self._llm_enabled():
            yield event.plain_result("网易云工具未启用。")
            return
        deny = self._deny_write(event)
        if deny:
            yield event.plain_result(deny)
            return
        title = name.strip()
        if not title:
            yield event.plain_result("歌单叫什么名字？")
            return
        plan = "要建一个{}歌单「{}」。回「确认」就建。".format(
            "私密" if private else "公开", title
        )
        self._set_pending(
            str(getattr(event, "unified_msg_origin", "") or ""),
            "playlist_create",
            {"name": title, "private": bool(private)},
            plan,
        )
        yield event.plain_result(plan)

    async def _resolve_song_arg(self, raw: str):
        """把用户给的东西解析成歌曲：纯 ID、网易云链接、或歌名。

        搜索接口对部分歌手（周杰伦这类）做了版权过滤，搜出来全是翻唱。
        这时候用户直接给歌曲 ID 或分享链接反而最快。
        """
        text = (raw or "").strip()
        if not text:
            return None
        if text.isdigit():
            return await self.client.song_info(text)
        m = re.search(r"(?:song\?id=|/song/)(\d{4,})", text)
        if m:
            return await self.client.song_info(m.group(1))
        song, _ = await self._song_from_query(text)
        return song

    async def _gen_tool_playlist_add(
        self, event: AstrMessageEvent, playlist: str = "", query: str = ""
    ):
        """把一首歌加进歌单。用户说「把…加到…歌单」时用。执行前需要确认。

        Args:
            playlist(string): 目标歌单名或 ID
            query(string): 歌名，可带歌手
        """
        if not self._llm_enabled():
            yield event.plain_result("网易云工具未启用。")
            return
        deny = self._deny_write(event)
        if deny:
            yield event.plain_result(deny)
            return
        if not query.strip() or not playlist.strip():
            yield event.plain_result("要加哪首、加到哪个歌单？")
            return
        try:
            lists = await self.client.user_playlists(limit=100)
        except NcmError as exc:
            yield event.plain_result("读歌单失败：{}".format(exc))
            return
        mine = [p for p in lists if p.get("mine")]
        target = next((p for p in mine if p.get("id") == playlist.strip()), None)
        if target is None:
            target = next(
                (p for p in mine if playlist.strip() in str(p.get("name") or "")), None
            )
        if target is None:
            names = "、".join(p.get("name", "") for p in mine[:8]) or "（没有自建歌单）"
            yield event.plain_result(
                "没找到叫「{}」的自建歌单。你有：{}".format(playlist.strip(), names)
            )
            return
        probe = None
        try:
            probe = await self._resolve_song_arg(query)
        except NcmError:
            probe = None
        if not probe:
            yield event.plain_result(
                "搜不到「{}」这首歌——搜索接口对部分歌手做了版权过滤，"
                "搜出来的全是翻唱，我不会瞎挑一个加进去。\n"
                "把网易云分享链接或歌曲 ID 发我，我用 ID 精确加。".format(query.strip())
            )
            return
        plan = "要把「{} — {}」加进歌单「{}」（现有 {} 首）。回「确认」就加。".format(
            probe.get("name"),
            artist_text(probe),
            target["name"],
            target.get("count") or 0,
        )
        self._set_pending(
            str(getattr(event, "unified_msg_origin", "") or ""),
            "playlist_add",
            {"playlist_id": target["id"], "query": query.strip()},
            plan,
        )
        yield event.plain_result(plan)

    async def _gen_tool_confirm_write(self, event: AstrMessageEvent):
        """执行刚才待确认的写操作（改昵称、建歌单、加歌）。用户回「确认」时用。"""
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        item = self._take_pending(umo)
        if not item:
            yield event.plain_result("没有待确认的操作，或者已经过期了。")
            return
        try:
            text = await self._apply_pending(item)
        except (NcmError, NcmAuthRequired) as exc:
            yield event.plain_result("没改成：{}".format(exc))
            return
        yield event.plain_result(text)

    @filter.llm_tool(name="netease_hot_search")
    async def tool_hot(self, event: AstrMessageEvent, limit: int = 15):
        """网易云热搜榜。用户问「最近什么歌火」「热搜上有什么」时用。

        Args:
            limit(number): 返回几条，默认 15
        """
        return await self._collect_tool(self._gen_tool_hot(event, limit=limit))

    @filter.llm_tool(name="netease_toplists")
    async def tool_toplists(self, event: AstrMessageEvent):
        """网易云榜单列表（飙升榜/新歌榜/热歌榜/原创榜等）。用户问「有哪些榜」时用。"""
        return await self._collect_tool(self._gen_tool_toplists(event))

    @filter.llm_tool(name="netease_toplist_songs")
    async def tool_toplist_songs(
        self, event: AstrMessageEvent, name: str = "", list_id: str = "", limit: int = 10
    ):
        """看某个榜单里的歌。用户说「飙升榜前十」「新歌榜有什么」时用。

        Args:
            name(string): 榜单名，如 飙升榜、新歌榜、热歌榜
            list_id(string): 榜单 ID，已知可直接给
            limit(number): 几首，默认 10
        """
        return await self._collect_tool(
            self._gen_tool_toplist_songs(
                event, name=name, list_id=list_id, limit=limit
            )
        )

    @filter.llm_tool(name="netease_set_profile")
    async def tool_set_profile(
        self, event: AstrMessageEvent, nickname: str = "", signature: str = ""
    ):
        """改网易云昵称或签名。用户说「把昵称改成…」「换个签名」时用。会先请求确认。

        Args:
            nickname(string): 新昵称，不改留空
            signature(string): 新签名，不改留空
        """
        return await self._collect_tool(
            self._gen_tool_set_profile(
                event, nickname=nickname, signature=signature
            )
        )

    @filter.llm_tool(name="netease_playlist_create")
    async def tool_playlist_create(
        self, event: AstrMessageEvent, name: str = "", private: bool = False
    ):
        """新建网易云歌单。用户说「建个歌单叫…」时用。会先请求确认。

        Args:
            name(string): 歌单名
            private(boolean): true 建私密歌单
        """
        return await self._collect_tool(
            self._gen_tool_playlist_create(event, name=name, private=private)
        )

    @filter.llm_tool(name="netease_playlist_add")
    async def tool_playlist_add(
        self, event: AstrMessageEvent, playlist: str = "", query: str = ""
    ):
        """把一首歌加进歌单。用户说「把…加到…歌单」时用。会先请求确认。

        Args:
            playlist(string): 目标歌单名或 ID
            query(string): 歌名，可带歌手
        """
        return await self._collect_tool(
            self._gen_tool_playlist_add(event, playlist=playlist, query=query)
        )

    @filter.llm_tool(name="netease_confirm_write")
    async def tool_confirm_write(self, event: AstrMessageEvent):
        """执行刚才待确认的写操作（改昵称/建歌单/加歌）。用户回「确认」时用。"""
        return await self._collect_tool(self._gen_tool_confirm_write(event))

    @filter.llm_tool(name="netease_daily_recommend")
    async def tool_daily(self, event: AstrMessageEvent, limit: int = 10):
        """每日推荐。用户问「今天听什么」「推荐几首」时用。

        Args:
            limit(number): 几首，默认 10
        """
        return await self._collect_tool(self._gen_tool_daily(event, limit=limit))

    @filter.llm_tool(name="netease_play_history")
    async def tool_history(self, event: AstrMessageEvent, all_time: bool = False, limit: int = 10):
        """播放历史。用户问「我最近听什么」时用。

        Args:
            all_time(boolean): true 取全部历史
            limit(number): 几首，默认 10
        """
        return await self._collect_tool(self._gen_tool_history(event, all_time=all_time, limit=limit))

    @filter.llm_tool(name="netease_private_threads")
    async def tool_private_threads(self, event: AstrMessageEvent, limit: int = 10):
        """私信会话列表。用户问「谁找我」「有没有私信」时用。

        Args:
            limit(number): 几个会话，默认 10
        """
        return await self._collect_tool(self._gen_tool_private_threads(event, limit=limit))

    @filter.llm_tool(name="netease_private_history")
    async def tool_private_history(self, event: AstrMessageEvent, user_id: str, limit: int = 10):
        """看和某个人的私信记录。

        Args:
            user_id(string): 对方账号 ID，纯数字
            limit(number): 几条，默认 10
        """
        return await self._collect_tool(self._gen_tool_private_history(event, user_id=user_id, limit=limit))

    @filter.llm_tool(name="netease_song_comments")
    async def tool_comments(self, event: AstrMessageEvent, keyword: str, limit: int = 5):
        """看某首歌的热门评论。

        Args:
            keyword(string): 歌名或歌曲 ID
            limit(number): 几条，默认 5
        """
        return await self._collect_tool(self._gen_tool_comments(event, keyword=keyword, limit=limit))

    @filter.llm_tool(name="netease_song_url")
    async def tool_song_url(self, event: AstrMessageEvent, keyword: str):
        """拿歌曲播放直链。

        Args:
            keyword(string): 歌名或歌曲 ID
        """
        return await self._collect_tool(self._gen_tool_song_url(event, keyword=keyword))

    @filter.llm_tool(name="netease_together_invite")
    async def tool_invite(self, event: AstrMessageEvent, acceptor_id: str = ""):
        """邀请某人一起听（发邀请卡到对方私信）。用户说「邀请我一起听」时用。

        Args:
            acceptor_id(string): 对方账号 ID，纯数字
        """
        return await self._collect_tool(self._gen_tool_invite(event, acceptor_id=acceptor_id))

    @filter.llm_tool(name="netease_send_private_message")
    async def tool_send_private(self, event: AstrMessageEvent, user_id: str, content: str):
        """给某个网易云账号发私信。用户明确要求发私信时才用。

        Args:
            user_id(string): 对方账号 ID，纯数字
            content(string): 要发的内容
        """
        return await self._collect_tool(self._gen_tool_send_private(event, user_id=user_id, content=content))

    @filter.llm_tool(name="netease_post_comment")
    async def tool_post_comment(self, event: AstrMessageEvent, keyword: str, content: str):
        """给某首歌发评论。用户明确要求评论时才用。

        Args:
            keyword(string): 歌名或歌曲 ID
            content(string): 评论内容
        """
        return await self._collect_tool(self._gen_tool_post_comment(event, keyword=keyword, content=content))

    @filter.llm_tool(name="netease_like_song")
    async def tool_like(self, event: AstrMessageEvent, keyword: str, like: bool = True):
        """喜欢或取消喜欢一首歌。

        Args:
            keyword(string): 歌名或歌曲 ID
            like(boolean): true 喜欢，false 取消
        """
        return await self._collect_tool(self._gen_tool_like(event, keyword=keyword, like=like))


# --------------------------------------------------------------------------- #
# 模块级小工具
# --------------------------------------------------------------------------- #
def fmt_song_block(song: Dict[str, Any]) -> str:
    lines = [
        "{} — {}".format(song.get("name") or "未知", artist_text(song)),
        "专辑：{}".format(song.get("album") or "—"),
        "时长：{}".format(duration_text(song.get("duration"))),
        "ID：{}".format(song.get("id")),
        "https://music.163.com/#/song?id={}".format(song.get("id")),
    ]
    return render.clip("\n".join(lines))
