"""把已核验的双人房文字作为原生 AstrBot 私聊事件处理。"""

from __future__ import annotations

import asyncio
import re
import time
from copy import copy
from uuid import UUID, uuid4

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.message_components import Plain
from astrbot.api.platform import (
    AstrBotMessage,
    MessageMember,
    MessageType,
    PlatformMetadata,
)

try:
    from .ncm_companion import scope_key
except ImportError:
    from ncm_companion import scope_key

PLUGIN = "astrbot_plugin_netease_together"
PLATFORM = "netease_together"
READ_TOOLS = {
    "netease_search_music", "netease_get_lyric", "netease_together_now",
    "netease_together_current_lyric",
}
PLAY_TOOLS = {
    "netease_together_control",
    "netease_together_play_song",
    "netease_together_queue",
    "netease_choose_next",
}


def private_owner(owner):
    parts = owner.split(":", 2)
    return (
        len(parts) == 3
        and bool(parts[0])
        and parts[1] == "FriendMessage"
        and bool(parts[2])
    )


def binding_key(uid, owner):
    return scope_key("native_personal_v1", uid, owner)


async def linked(plugin, key):
    if not private_owner(key.owner):
        return False
    return await plugin._kv_get(binding_key(key.uid, key.owner), "") == key.peer


async def bind_peer(native, owner, text):
    """只能从既有管理员私聊发起。绑定始终针对指定账号和当前听友。"""
    p = native.p
    uid = str(p.engine._uid or "")
    if not private_owner(owner) or not uid:
        return "请在已登录的管理员私聊中操作。"
    storage = binding_key(uid, owner)
    if text == "解绑":
        await p.put_kv_data(storage, "")
        if native.key and native.key.owner == owner:
            await native.stop()
        return "已解除本会话共享。原聊天记录仍可在后台查看。"
    key, link = native.key, native.link
    if key is None or key.owner != owner or not await native.verify(key, link):
        return "请先在本私聊建房并开启网易云聊天，等双方进房、聊天已连接后再绑定。"
    if text == "绑定":
        if await linked(p, key):
            return "已共享当前私聊。发送 /一起听 聊天 解绑 可取消共享。"
        return (
            f"当前听友的网易云用户 ID 为 {key.peer}。确认是你本人后，发送 "
            f"/一起听 聊天 绑定 {key.peer}。绑定后对方能使用此私聊的人设、对话上下文和普通工具。"
        )
    if text.split() != ["绑定", key.peer] or not native.valid(key, link):
        return "绑定失败，指定 ID 与当前听友不一致。"
    await p.put_kv_data(storage, key.peer)
    native.binding_changed = time.monotonic()
    return "已绑定当前听友。从下一条消息起共用本私聊的人设、上下文和普通工具，回复仍发到网易云。"


async def archive(native, key, role, text):
    """单独的后台聊天记录，不把 QQ 私聊内容写入镜像。只存文字和获回执的回复。"""
    p = native.p
    if not p._c("chat_save_history", True):
        return
    mgr = getattr(p.context, "message_history_manager", None)
    if mgr is None:
        native.archive_error = True
        return
    try:
        username = p.context.get_config().get("dashboard", {}).get("username")
        if not username:
            raise ValueError("missing dashboard owner")
        sid = str(
            UUID(hex=scope_key("history", username, key.uid, key.owner, key.peer)[7:39])
        )
        db = mgr.db
        async with native.archive_lock:
            session = await db.get_platform_session_by_id(sid)
            if not session:
                session = await db.create_platform_session(
                    creator=username,
                    platform_id="webchat",
                    session_id=sid,
                    display_name=f"网易云一起听 · 听友 {key.peer[-4:]} · {sid[:4]}",
                    is_group=0,
                )
            if session.creator != username or session.platform_id != "webchat":
                raise ValueError("archive owner mismatch")
            await mgr.insert(
                platform_id="webchat",
                user_id=sid,
                content={"type": role, "message": [{"type": "plain", "text": text}]},
                sender_id=f"ncm_{key.peer}" if role == "user" else "bot",
                sender_name="网易云听友" if role == "user" else "bot",
                max_messages=1000,
            )
            await db.update_platform_session(sid)
        native.archive_error = False
    except Exception as exc:
        native.archive_error = True
        logger.warning("[netease] 后台记录写入失败：%s", type(exc).__name__)


class NativeOnly(filter.CustomFilter):
    def filter(self, event, cfg):
        return isinstance(event, RoomEvent)


class RoomEvent(AstrMessageEvent):
    """原生事件使用独立的平台身份。只在已绑定时共享私聊的会话标识。"""

    def __init__(self, native, key, link, text, shared):
        self.native = native
        self.key, self.link, self.shared = key, link, shared
        self.finished = asyncio.Event()
        self.expired = False
        self.binding_version = native.binding_changed
        self.action_result = ""
        self.control_lock = asyncio.Lock()
        self.action_taken = False
        msg = AstrBotMessage()
        msg.type = MessageType.FRIEND_MESSAGE
        msg.self_id = f"ncm_{key.uid}"
        msg.sender = MessageMember(user_id=f"ncm_{key.peer}", nickname="网易云听友")
        msg.session_id = scope_key("private", key.uid, key.owner, key.peer)
        msg.message_id = uuid4().hex
        msg.message_str = text
        msg.message = [Plain(text)]
        msg.raw_message = {"source": PLATFORM}
        msg.timestamp = int(time.time())
        meta = PlatformMetadata(name=PLATFORM, description="网易云一起听", id=PLATFORM)
        super().__init__(text, msg, meta, msg.session_id)
        if shared:
            self.unified_msg_origin = key.owner
            msg.session_id = self.session_id
        self.set_extra("_api_key_allow_admin_role", False)
        self.set_extra("netease_together", True)
        self.set_extra("netease_shared_session", shared)
        self.role = "member"
        self.is_at_or_wake_command = True

    @property
    def plugins_name(self):
        return self._native_plugins

    @plugins_name.setter
    def plugins_name(self, names):
        # 未绑定的听友不应触发私聊里的其他自动化插件。
        if self.shared:
            self._native_plugins = names
        else:
            self._native_plugins = [PLUGIN] if names is None or PLUGIN in names else []

    def active(self):
        return (
            not self.expired
            and self.binding_version == self.native.binding_changed
            and self.native.valid(self.key, self.link)
        )

    def is_admin(self):
        return False

    def is_stopped(self):
        return not self.active() or super().is_stopped()

    def cleanup_temporary_local_files(self):
        try:
            super().cleanup_temporary_local_files()
        finally:
            self.finished.set()

    @staticmethod
    def _plain(chain):
        if not chain or getattr(chain, "type", "") in (
            "reasoning",
            "tool_call",
            "tool_calls",
            "tool_result",
            "tool_call_result",
            "audio_chunk",
            "break",
        ):
            return ""
        return "".join(part.text for part in chain.chain if isinstance(part, Plain))

    async def send(self, message):
        text = self._plain(message).strip()
        if not text or not self.active():
            return
        self._has_send_oper = True
        # 忽略图片、凭据和内部工具帧。只有当前连接能收到回复。
        if re.search(r"(?i)MUSIC_U\s*=|__csrf\s*=|music\.163\.com/login\?", text):
            return
        for start in range(0, len(text), 500):
            if not self.active() or not await self.native.send(
                self.key, self.link, text[start : start + 500]
            ):
                return
        await super().send(message)

    async def send_streaming(self, generator, use_fallback=False):
        chunks = []
        async for part in generator:
            if not self.active():
                return
            chunks.append(self._plain(part))
        if chunks:
            await self.send(MessageChain(chain=[Plain("".join(chunks))]))

    def restrict_tools(self, req):
        tools = getattr(req, "func_tool", None)
        if not tools:
            return
        allowed = set(READ_TOOLS)
        if self.native.p._c("chat_allow_control", True) and not self.action_taken:
            allowed.update(PLAY_TOOLS)
        if not self.native.p._llm_enabled():
            allowed.clear()
        scoped = copy(tools)
        scoped.tools = [
            t
            for t in tools.tools
            if t.name in allowed or (self.shared and not t.name.startswith("netease_"))
        ]
        req.func_tool = scoped

    async def execute(self, action, arg=""):
        async with self.control_lock:
            if not self.active() or not await self.native.verify(self.key, self.link):
                return "当前房间已变更，取消操作。"
            if not self.native.p._c("chat_allow_control", True):
                return "房间播放控制已关闭。"
            if self.action_taken:
                return self.action_result or "此消息已处理，不重复执行。"
            self.action_taken = True
            self.action_result = "操作未确认，不要重复执行。"
            try:
                if action == "choose":
                    c = self.native.p._comp
                    if not c.playing:
                        self.action_result = "两人一起播放音乐后才能选歌。"
                    else:
                        self.action_result = await c.choose(
                            c.serial, False, request=arg, guard=self.active
                        )
                else:
                    self.action_result = await self.native.control(
                        self.key, self.link, action, arg
                    )
            except Exception as exc:
                logger.warning("[netease] 房间操作未确认：%s", type(exc).__name__)
            return self.action_result


async def dispatch(native, key, link, text, *, recorded=False, received_at=None):
    p = native.p
    shared = await linked(p, key)
    if received_at is not None and received_at < native.binding_changed:
        return
    if not native.valid(key, link):
        return
    event = RoomEvent(native, key, link, text, shared)
    if not recorded:
        await archive(native, key, "user", text)
    if not event.active():
        return
    try:
        p.context.get_event_queue().put_nowait(event)
        await asyncio.wait_for(event.finished.wait(), timeout=150)
    except asyncio.TimeoutError:
        native.last_send = "AstrBot 本轮响应超时，已丢弃迟到回复。"
    finally:
        event.expired = True
