"""QQ 私聊与双人房听友的一对一绑定。临时挑战只存于当前进程。"""

from __future__ import annotations

import re
import secrets
import time
from dataclasses import dataclass

try:
    from .ncm_companion import scope_key
except ImportError:
    from ncm_companion import scope_key


def private_owner(owner):
    parts = owner.split(":", 2)
    return (
        len(parts) == 3
        and bool(parts[0])
        and parts[1] == "FriendMessage"
        and bool(parts[2])
    )


def qq_origin(event):
    """只认 QQ 适配器的真实私聊。拒绝群、转发的房间事件和复用的会话 ID。"""
    umo = str(getattr(event, "unified_msg_origin", "") or "")
    if not private_owner(umo):
        return ""
    adapter, _, sid = umo.split(":", 2)
    name = str(getattr(event, "get_platform_name", lambda: adapter)()).lower()
    if name not in {"aiocqhttp", "qq", "qq_official", "qqofficial"}:
        return ""
    sender = str(event.get_sender_id() or "")
    if sender != sid or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", sid):
        return ""
    if getattr(event, "get_platform_id", lambda: adapter)() != adapter:
        return ""
    return umo


def binding_key(uid, owner):
    return scope_key("native_personal_v1", uid, owner)


def _store(uid):
    return scope_key("native_customers_v1", str(uid))


def pairing_message(text):
    return bool(
        re.match(r"^/?(?:一起听\s*)?(?:绑定|确认绑定|解绑|取消绑定)", text.strip())
    )


@dataclass
class Challenge:
    owner: str
    key: object
    link: object
    issued: float
    verified: bool = False


class Customers:
    """写入由插件的 room_lock 串行化。一个 KV 值同时维护双方唯一性。"""

    def __init__(self, native):
        self.n = native
        self.p = native.p
        self.pending = {}
        self.attempts = 0
        self.retry_at = 0.0

    def reset(self):
        self.pending.clear()
        self.attempts = 0
        self.retry_at = 0.0

    async def records(self, uid):
        if not uid:
            return {}
        rows = await self.p.get_kv_data(_store(uid), {})
        if (
            not isinstance(rows, dict)
            or any(
                not isinstance(peer, str)
                or not isinstance(umo, str)
                or not private_owner(umo)
                for peer, umo in rows.items()
            )
            or len(set(rows.values())) != len(rows)
        ):
            raise ValueError("invalid binding data")
        return dict(rows)

    async def save(self, uid, rows):
        if await self.p.put_kv_data(_store(uid), rows) is False:
            raise OSError("binding storage unavailable")

    async def route(self, uid, peer, owner):
        if not uid or not peer:
            return ""
        rows = await self.records(uid)
        if peer in rows:
            return rows[peer]
        if private_owner(owner) and owner not in rows.values():
            if await self.p.get_kv_data(binding_key(uid, owner), "") == peer:
                return owner
        return ""

    async def peer(self, uid, umo):
        if not umo or not uid:
            return ""
        rows = await self.records(uid)
        return next((peer for peer, dest in rows.items() if dest == umo), "")

    async def changed(self, peer):
        n, p = self.n, self.p
        if not peer or peer != p._comp.peer:
            return
        self.reset()
        # Windows 的 monotonic 可能在快速绑定/解绑之间返回同一毫秒刻度。
        n.binding_changed = max(time.perf_counter(), n.binding_changed + 0.000001)
        n.history.clear()
        p._ctx_cache = None
        async with p._comp.lock:
            await p._comp.switch_listener(peer)

    async def unlink(self, uid, origin, peer):
        rows = await self.records(uid)
        if rows.get(peer) != origin:
            return "请回原 QQ 私聊解绑。"
        await self.p.put_kv_data(binding_key(uid, origin), "")
        del rows[peer]
        await self.save(uid, rows)
        await self.changed(peer)
        return "已解除绑定。原 QQ 聊天记录保留。"

    def prune(self):
        now = time.perf_counter()
        self.pending = {
            code: ch
            for code, ch in self.pending.items()
            if now - ch.issued < 180 and self.n.valid(ch.key, ch.link)
        }

    async def command(self, event, cmd):
        origin = qq_origin(event)
        if not origin:
            return "请用自己的 QQ 私聊机器人进行绑定，群聊不能共享私聊。"
        p, n = self.p, self.n
        async with p._room_lock:
            if not p.client.logged_in:
                return "请先让管理员登录网易云。"
            uid = str(await p.engine.my_uid())
            rows = await self.records(uid)
            peer = next((k for k, v in rows.items() if v == origin), "")
            legacy = await p.get_kv_data(binding_key(uid, origin), "")
            if not isinstance(legacy, str) or legacy in rows:
                legacy = ""
            self.prune()
            owned = {
                code: ch for code, ch in self.pending.items() if ch.owner == origin
            }
            if cmd == "解绑":
                for code in owned:
                    self.pending.pop(code)
                if peer:
                    return await self.unlink(uid, origin, peer)
                if legacy:
                    await p.put_kv_data(binding_key(uid, origin), "")
                    await self.changed(legacy)
                    return "已解绑，后续网易云消息使用独立会话。原 QQ 聊天记录保留。"
                return "未绑定，已取消待确认的申请。"
            if peer or legacy:
                return f"本 QQ 已绑定网易云尾号 {(peer or legacy)[-4:]}，进房后自动识别。可发 /一起听 解绑。"
            if cmd == "绑定状态":
                if owned:
                    ch = next(iter(owned.values()))
                    if ch.verified:
                        return f"网易云尾号 {ch.key.peer[-4:]} 已验证。核对本人账号后发 /一起听 确认绑定。"
                    return "等待在本人网易云一起听对话中输入绑定码。"
                return "当前 QQ 未绑定。进房后在这里发 /一起听 绑定。"
            key, link = n.key, n.link
            if cmd == "确认绑定":
                ch = next((item for item in owned.values() if item.verified), None)
                if not ch:
                    return "尚未验证或申请已过期。请先发 /一起听 绑定。"
                if (
                    ch.key is not key
                    or ch.link is not link
                    or key.uid != uid
                    or await self.route(uid, key.peer, key.owner)
                    or not await n.verify(key, link)
                    or time.perf_counter() - ch.issued >= 180
                ):
                    return "房间或绑定状态有变化，请重新申请。"
                rows[key.peer] = origin
                await self.save(uid, rows)
                await self.changed(key.peer)
                return "已绑定。从下一条消息起共享本 QQ 私聊、人设、记忆和普通工具。在哪问就在哪回。"
            if not key or key.uid != uid or not n.valid(key, link):
                return "请先进入一起听双人房，等网易云聊天连接成功后再申请。"
            if len(self.pending) >= 64 and not owned:
                return "申请较多，请稍后再试。"
            for code in owned:
                self.pending.pop(code)
            code = f"{secrets.randbelow(10**8):08d}"
            while code in self.pending:
                code = f"{secrets.randbelow(10**8):08d}"
            self.pending[code] = Challenge(origin, key, link, time.perf_counter())
            return (
                f"请在你自己的网易云一起听聊天中发送「绑定 {code}」，3 分钟内有效。"
                "不要转发。然后回本 QQ 发 /一起听 绑定状态 核对账号，再发 /一起听 确认绑定。"
                "确认后该网易云账号将能使用本私聊的上下文、人设、记忆和普通工具。"
            )

    async def accept(self, key, link, text, when):
        """从真实房间消息取听友身份，拒绝文本里自称的 UID。"""
        match = re.fullmatch(r"/?(?:一起听\s*)?绑定\s*([0-9]{8})", text.strip())
        if not match:
            return "请在自己的 QQ 私聊发 /一起听 绑定 获取绑定码。解绑请回 QQ 发 /一起听 解绑。"
        async with self.p._room_lock:
            self.prune()
            now = time.perf_counter()
            if now >= self.retry_at:
                self.attempts = 0
                self.retry_at = now + 60
            if self.attempts >= 5:
                return "尝试次数过多，请稍后再试。"
            ch = self.pending.get(match[1])
            if (
                not ch
                or ch.verified
                or when < ch.issued
                or ch.key is not key
                or ch.link is not link
                or not await self.n.verify(key, link)
                or time.perf_counter() - ch.issued >= 180
            ):
                self.attempts += 1
                return "绑定码无效或已过期，请回 QQ 重新申请。"
            if await self.route(key.uid, key.peer, key.owner):
                return "本网易云已绑定，请先用原 QQ 解绑。"
            ch.verified = True
            return "网易云验证成功。请回发起申请的 QQ 私聊发 /一起听 绑定状态 核对，再发 /一起听 确认绑定。"
