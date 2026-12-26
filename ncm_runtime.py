"""会话授权、登录生命周期及房间后台维护。"""

from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path
from uuid import uuid4

from astrbot.api import logger

try:
    from .ncm_client import NcmClient, NcmError
    from .together import TogetherEngine, TogetherError
    from .ncm_companion import Companion
    from .ncm_room_chat import RoomChat, MODES
    from . import card_render
except ImportError:
    from ncm_client import NcmClient, NcmError
    from together import TogetherEngine, TogetherError
    from ncm_companion import Companion
    from ncm_room_chat import RoomChat, MODES
    import card_render


def origin(event):
    return str(getattr(event, "unified_msg_origin", "") or "")


def private(event):
    check = getattr(event, "is_private_chat", None)
    return bool(check()) if callable(check) else ":FriendMessage:" in origin(event)


class Runtime:
    def _setup_runtime(self):
        self._room_lock = asyncio.Lock()
        self._recovery_event = asyncio.Event()
        self._recreate_after = 0.0
        self._logged_cooldown = None
        self._auth_lock = asyncio.Lock()
        self._qr_task = None
        self._watch_task = None
        self._probe_task = None
        self._probe_data = None
        self._room_id = self._owner = self._admin_chat = ""
        self._ctx_cache = None
        self._auth_check = self._clean_at = self._broadcast_after = 0
        self._failures = self._misses = 0
        self._last_song = ""
        self._comp = Companion(self)
        self._native = RoomChat(self)
        self._lease = None
        self._media = None
        self.client = self._client()
        self.engine = self._engine()
        card_render.set_font(self._c("font_path", ""))

    def _client(self, cookie=""):
        return NcmClient(
            cookie=cookie,
            timeout=float(self._c("request_timeout", 12) or 12),
            proxy=self._c("http_proxy", ""),
            logger=logger,
            appver=self._c("client_appver", ""),
            versioncode=self._c("client_versioncode", ""),
            osver=self._c("client_osver", ""),
        )

    def _engine(self):
        engine = TogetherEngine(
            self.client,
            logger=logger,
            heartbeat_interval=float(self._c("heartbeat_interval", 3) or 3),
            room_max_age=float(self._c("room_max_age", 1680) or 0),
            auto_advance=bool(self._c("host_auto_advance", False)),
        )
        engine.room_lock = self._room_lock
        engine.recovery_event = self._recovery_event
        engine.join_sync_progress = bool(self._c("join_sync_progress", True))
        return engine

    def _private_admin(self, event):
        return bool(origin(event)) and private(event) and self._is_admin(event)

    def _room_denied(self, event, write=False):
        owner = getattr(self, "_owner", "")
        if owner and owner != origin(event):
            return "房间绑定在其他会话。请管理员在私聊中用 /一起听 接管。"
        if self._is_admin(event):
            return None
        if owner:
            sender = str(event.get_sender_id() or "")
            keys = (
                ["room_controllers"] if write else ["room_controllers", "room_viewers"]
            )
            if sender and any(sender in map(str, self._c(k, []) or []) for k in keys):
                return None
        return "仅管理员或绑定会话内的授权用户可操作。"

    def _media_path(self, prefix):
        if self._media is None:
            configured = self._c("data_dir", "")
            if configured:
                root = Path(configured)
            else:
                try:
                    from astrbot.api.star import StarTools

                    root = Path(
                        StarTools.get_data_dir("astrbot_plugin_netease_together")
                    )
                except (ImportError, AttributeError, TypeError):
                    root = Path("data/plugin_data/astrbot_plugin_netease_together")
            self._media = root.resolve() / "media"
            self._media.mkdir(parents=True, exist_ok=True)
        self._clean_media()
        return str(self._media / (prefix + "_" + uuid4().hex + ".png"))

    def _claim(self):
        """同一数据目录只运行一份房间维护任务，进程退出时系统释放锁。"""
        if self._lease:
            return
        self._media_path("card")
        handle = (self._media.parent / "room.lock").open("a+b")
        try:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            handle.close()
            raise TogetherError(
                "同一数据目录已有网易云插件在运行，请停止旧实例再加载。"
            ) from exc
        self._lease = handle

    def _clean_media(self):
        if not self._media or time.monotonic() < self._clean_at:
            return
        self._clean_at = time.monotonic() + 300
        for prefix, age in (("qr", 600), ("card", 3600)):
            for path in self._media.glob(prefix + "_" + "[0-9a-f]" * 32 + ".png"):
                try:
                    if (
                        not path.is_symlink()
                        and path.stat().st_mtime < time.time() - age
                    ):
                        path.unlink()
                except OSError:
                    continue  # Windows 文件可能仍被适配器占用，下一轮再清理。

    async def _cancel(self, attr):
        task = getattr(self, attr, None)
        if task and task is not asyncio.current_task():
            setattr(self, attr, None)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _start(self):
        if self._watch_task and not self._watch_task.done():
            return
        cleared = await self.get_kv_data("cookie_cleared", False)
        self._claim()
        if not hasattr(self.cfg, "save_config"):
            mode = await self._kv_get("chat_channel", self._native.mode)
            self._native.mode = MODES.get(mode, "QQ")
        if not cleared:
            cookie = (
                await self._kv_get("cookie", "")
                or self._c("cookie", "")
                or os.environ.get("NETEASE_COOKIE", "")
            )
            self.client.set_cookie(cookie)
        self._admin_chat = await self._kv_get("admin_chat", "")
        if self.client.logged_in:
            # v2.3.3 的 owner 可能属于上一次建房，不把新链接发给未经核实的旧会话。
            if await self._kv_get("room_account", ""):
                self._owner = await self._kv_get("room_owner", "")
            self._room_id = await self._kv_get("room_id", "") or self._c(
                "default_room_id", ""
            )
            self.engine.import_state(await self._kv_get("ncm_host_state", {}))
            saved = await self._kv_get("host_room", {})
            if saved and saved.get("roomId") and saved.get("roomId") == self._room_id:
                self.engine._lost_room = saved
                self.engine._host_dead = True
                try:
                    await self._recover()
                except Exception as exc:
                    logger.warning("[netease] 房间恢复待重试：%s", type(exc).__name__)
        self._watch_task = asyncio.create_task(self._watch_loop())

    async def _shutdown(self):
        await self._cancel("_probe_task")
        self._probe_data = None
        await self._cancel("_qr_task")
        await self._cancel("_watch_task")
        await self._native.stop()
        await self._comp.stop()
        await self.engine.stop_host_loop()
        await self._kv_set("ncm_host_state", self.engine.export_state())
        await self.client.close()
        if self._lease:
            self._lease.close()
            self._lease = None

    async def _bind(self, event, room):
        owner = origin(event)
        if not owner:
            raise TogetherError("无法识别会话。")
        if owner != self._owner or room != self._room_id:
            await self._native.stop()
            await self._comp.stop()
            self._broadcast_after = 0
            self._last_song = ""
            self._last_action = None
            self._misses = 0
            await self._kv_set("watchers", [])
        if self._private_admin(event):
            self._admin_chat = owner
            await self._kv_set("admin_chat", owner)
        self._room_id, self._owner = room, owner
        self._ctx_cache = None
        await self._kv_set(
            "room_account",
            self.engine._uid or self.engine.host_state().get("creatorId", ""),
        )
        await self._kv_set("room_owner", owner)
        await self._kv_set("room_id", room)
        await self._persist_host()

    async def _forget_room(self):
        await self._native.stop()
        await self._comp.stop()
        self._room_id = self._owner = self._last_song = ""
        self._ctx_cache = self._last_action = None
        self._misses = 0
        for key, value in (
            ("room_owner", ""),
            ("room_id", ""),
            ("host_room", {}),
            ("room_account", ""),
            ("watchers", []),
            ("ncm_host_state", {}),
        ):
            await self._kv_set(key, value)

    async def _takeover_room(self, event):
        """管理员显式接管。核验、切换及持久化与自动恢复共用一把锁。"""
        async with self._room_lock:
            if not self._private_admin(event):
                return "接管仅限管理员私聊。"
            engine = self.engine
            current = await engine.current_room()
            if current.get("inRoom") is False and not current.get("roomId"):
                if not (self._owner or self._room_id or engine.is_host or engine.host_lost):
                    return "网易云确认当前没有房间，可以发「/一起听 建房」或分享手机邀请。"
                # 旧会话仍在时再次确认。单次空状态不应解绑或停止保活。
                await asyncio.sleep(0.5)
                current = await engine.current_room()
                if current.get("inRoom") is False and not current.get("roomId"):
                    await engine.stop_host_loop()
                    engine._host = None
                    engine._host_dead = engine._idle_closed = False
                    engine._lost_room = {}
                    engine._joined_chat = ("", "")
                    engine._last_presence = {}
                    await self._forget_room()
                    logger.info("[netease] 管理员接管时两次确认已离房，已解除失效绑定。")
                    return "网易云两次确认当前没有房间，已清除旧房间绑定。可以发「/一起听 建房」或分享手机邀请。"
            if (current.get("inRoom") is not True or not current.get("roomId")
                    or str(current.get("creatorId") or "") in ("", "0", "-1")):
                return "网易云未返回完整的房间身份，保留原绑定，请稍后重试。"
            if str(current["creatorId"]) != await engine.my_uid():
                return "此账号不是房主，不能接管。"
            await engine.host_attach(current["roomId"], current["creatorId"],
                                     room_info=current.get("roomInfo"))
            await self._bind(event, current["roomId"])
            logger.info("[netease] 已核实房主身份并绑定当前管理员私聊。")
            return ("已接管原房间并绑定当前私聊。心跳：" + engine.heartbeat_status()
                    + "。歌单：" + engine.queue_status() + "。\n"
                    "发「/一起听 链接」获取当前邀请，或发「/一起听 退出」结束原房间。")

    async def _checked_link(self, event, room=""):
        async with self._room_lock:
            return await self._checked_link_locked(event, room)

    async def _checked_link_locked(self, event, room):
        engine = self.engine
        expected = room or engine.host_room_id
        if not self._can_share_room(event, expected):
            raise TogetherError("请先确认机器人是房主，并在绑定会话获取链接。")
        await engine.verify_host_invite()
        if self.engine is not engine or not self._can_share_room(event, expected):
            raise TogetherError("房间或绑定会话已变更，请重新获取邀请。")
        return engine.host_links()["official"]

    async def _begin_probe(self, event):
        async with self._room_lock:
            if not self._private_admin(event) or self._owner != origin(event):
                return "请在已绑定的管理员私聊发起检测。"
            if self._probe_task and not self._probe_task.done():
                return "进房检测正在进行，请发「/一起听 检测结果」查看记录。"
            link = await self._checked_link_locked(event, self._room_id)
            engine = self.engine
            host = engine._host
            data = {
                "owner": origin(event), "start": time.monotonic(), "done": False,
                "events": [], "samples": 0, "unknown": 0, "acks": 0, "rejects": 0,
                "song": "有" if "songId=&" not in link else "无",
                "first_ack": host.get("_ackCount", 0), "first_reject": host.get("_rejectCount", 0),
            }
            self._probe_data = data
            self._probe_task = asyncio.create_task(self._observe_join(engine, host, data))
            return ("开始观察 30 秒。请在手机上打开下方邀请，随后发「/一起听 检测结果」。"
                    "\n" + link)

    @staticmethod
    def _member_state(reply, host):
        if not isinstance(reply, dict) or str(reply.get("code", 200)) != "200":
            return "状态未知"
        data = reply.get("data", reply)
        if not isinstance(data, dict):
            return "状态未知"
        room = data.get("roomInfo") or {}
        if not isinstance(room, dict):
            return "状态未知"
        if any(room.get(k) and data.get(k) and str(room[k]) != str(data[k])
               for k in ("roomId", "creatorId")):
            return "状态未知"
        rid = str(room.get("roomId") or data.get("roomId") or "")
        uid = str(room.get("creatorId") or data.get("creatorId") or "")
        me = str(host["creatorId"])
        if data.get("inRoom") is False:
            return "状态未知" if rid else "接口报告房主离房"
        if not rid or not uid or uid in {"0", "-1"}:
            return "状态未知"
        if rid != str(host["roomId"]) or uid != me:
            return "房间或房主已变化"
        users = room.get("roomUsers")
        if not isinstance(users, list):
            return "未读到成员列表"
        ids = {str(u.get("userId") or "") for u in users if isinstance(u, dict)}
        if not ids or me not in ids or len(ids) != len(users) or ids & {"", "0", "-1"}:
            return "未读到成员列表"
        return "检测到听友" if len(ids) > 1 else "只有房主"

    async def _observe_join(self, engine, host, data, *, duration=30.0, interval=2.0):
        # 仅查询本账号所在房间。无需收集聊天正文、用户标识或邀请原文。
        start = data["start"]
        runner = asyncio.current_task()

        def active():
            return (self._probe_task is runner and self._probe_data is data and self._owner == data["owner"]
                    and self.engine is engine and engine._host is host)

        def record(state):
            events = data["events"]
            if not events or events[-1][1] != state:
                events.append((int(time.monotonic() - start), state))

        def beats():
            data["acks"] = host.get("_ackCount", 0) - data["first_ack"]
            data["rejects"] = host.get("_rejectCount", 0) - data["first_reject"]

        try:
            while active() and time.monotonic() - start < duration:
                tick = time.monotonic()
                try:
                    reply = await asyncio.wait_for(
                        engine.client.eapi("listen/together/status/get", {}),
                        timeout=min(3.0, max(0.01, start + duration - tick)),
                    )
                    state = self._member_state(reply, host)
                except Exception:
                    state = "状态未知"
                if not active():
                    break
                data["samples"] += 1
                if state in ("状态未知", "未读到成员列表"):
                    data["unknown"] += 1
                record(state)
                beats()
                delay = min(start + duration, tick + interval) - time.monotonic()
                if delay > 0:
                    await asyncio.sleep(delay)
        finally:
            beats()
            if not active():
                record("原房保活或会话已改变，结束观察")
            data["done"] = True

    def _probe_report(self, event):
        data = self._probe_data
        if (not data or not self._private_admin(event) or data["owner"] != origin(event)
                or time.monotonic() - data["start"] > 600):
            return "没有本会话最近 10 分钟的记录，请发「/一起听 进房检测」。"
        observations = " → ".join(f"{t}秒 {state}" for t, state in data["events"])
        lines = [
            "进房检测" + ("已结束" if data["done"] else "进行中"),
            f"邀请带歌曲：{data['song']}。收到心跳确认 {data['acks']} 次，488 拒绝 {data['rejects']} 次。",
            f"采样 {data['samples']} 次，成员不明 {data['unknown']} 次。",
            observations or "等待首次采样。",
        ]
        if data["rejects"]:
            lines.append("原房心跳收到 488，先发「/一起听 诊断」确认是否已换房。")
        else:
            lines.append("采样可能错过短暂的进出，无法仅凭记录判断手机系统。")
        return "\n".join(lines)

    async def _create_room(self, event):
        async with self._room_lock:
            deny = self._room_denied(event, True)
            if deny:
                raise TogetherError(deny)
            info = await self.engine.host_create()
            await self._bind(event, info["roomId"])
            return info

    async def _leave_room(self, event, room):
        async with self._room_lock:
            if self._room_denied(event, True) or room != self._room_id:
                raise TogetherError("房间已变化，请重新查询。")
            await self.engine.leave(room)
            await self._forget_room()

    async def _change_account(self, event, cookie=""):
        # 先立登出标记，避免写入中断后旧配置复活。
        async with self._room_lock:
            await self.put_kv_data("cookie_cleared", True)
            await self._cancel("_probe_task")
            self._probe_data = None
            await self._native.stop()
            await self._comp.stop()
            await self.engine.stop_host_loop()
            await self.client.close()
            self.client = self._client(cookie)
            self.engine = self._engine()
            await self._forget_room()
            self._write_pending = {}
            self._notified = self._invalid = False
            self._failures = 0
            self._auth_check = time.monotonic() + 1800
            self._admin_chat = origin(event) if cookie else ""
            await self.put_kv_data("admin_chat", self._admin_chat)
            await self.put_kv_data("cookie", cookie)
            if self.cfg is not None and self.cfg.get("cookie"):
                self.cfg["cookie"] = ""
                if hasattr(self.cfg, "save_config"):
                    self.cfg.save_config()
            if cookie:
                await self.put_kv_data("cookie_cleared", False)

    async def _validate(self, candidate, event):
        await candidate.close()
        if not candidate.logged_in:
            return "没有收到有效登录凭据，未切换账号。请重新扫码。"
        account = await candidate.account()
        if (
            not account.get("loggedIn")
            or not account.get("userId")
            or not candidate.logged_in
        ):
            return "账号校验未通过，未保存登录状态。"
        await self._change_account(event, candidate.cookie)
        return "登录成功：" + str(account.get("nickname") or account["userId"])

    async def _login(self, event, kind, value=""):
        if not self._private_admin(event):
            return "账号操作仅限管理员私聊。"
        async with self._auth_lock:
            await self._cancel("_qr_task")
            if kind == "logout":
                await self._change_account(event)
                return "已登出，房间和登录状态已清除。"
            candidate = self._client()
            try:
                if kind == "cookie":
                    candidate.set_cookie(value)
                else:
                    phone, password = value.split(maxsplit=1)
                    await candidate.login_cellphone(phone, password)
                return await self._validate(candidate, event)
            finally:
                await candidate.close()

    async def _begin_qr(self, event):
        if not self._private_admin(event):
            return "扫码登录仅限管理员私聊。"
        async with self._auth_lock:
            if self._qr_task and not self._qr_task.done():
                return "已有二维码等待确认，请先扫码或等它过期。"
            candidate = self._client()
            try:
                info = await candidate.qrcode_create()
                path = self._make_qr_image(info["url"])
                sent = False
                if path:
                    try:
                        sent = await self._deliver_qr(origin(event), path)
                    except Exception:
                        pass
                if not sent:
                    # 直接发给管理员，不把一次性链接送入模型上下文。
                    sent = await self._say_in(
                        origin(event), "用网易云 App 确认登录：\n" + info["url"]
                    )
                if not sent:
                    await candidate.close()
                    return "登录消息发送失败，请检查平台适配器后重试。"
                self._qr_task = asyncio.create_task(
                    self._poll_qr(candidate, event, info["key"])
                )
            except BaseException:
                await candidate.close()
                raise
            return "登录请求已发出，手机确认后会通知你。"

    async def _poll_qr(self, candidate, event, key):
        deadline = time.monotonic() + float(self._c("qr_timeout", 120))
        result = "二维码已过期，请重新扫码。"
        try:
            while time.monotonic() < deadline:
                await asyncio.sleep(3)
                try:
                    code = (await candidate.qrcode_check(key)).get("code")
                except NcmError:
                    continue
                if code == 803:
                    result = await self._validate(candidate, event)
                    break
                if code == 800:
                    break
        except Exception as exc:
            logger.warning("[netease] 扫码校验失败：%s", type(exc).__name__)
            result = "扫码校验失败，请用 /ncm 状态 确认后重试。"
        finally:
            await candidate.close()
        await self._say_in(origin(event), result)

    def tick_seconds(self):
        if not self.engine.is_host:
            return max(5, int(self._c("guest_report_interval", 8)))
        return max(5, int(self._c("presence_interval", 12)))

    async def _recover(self):
        engine = self.engine
        saved = getattr(engine, "_lost_room", {})
        if not engine.host_lost or saved.get("roomId") != self._room_id:
            return
        if not saved.get("creatorId"):
            raise NcmError("缺少已保存房间的房主信息，请在管理员私聊中确认房间。")
        if str(saved["creatorId"]) != await engine.my_uid():
            logger.warning("[netease] 后台复核发现账号已变更，取消恢复。")
            engine._host_dead = False
            await self._forget_room()
            return
        try:
            current = await engine.current_room()
        except NcmError:
            logger.warning("[netease] 后台复核暂时无法获取账号状态，保留绑定。")
            raise
        if current.get("inRoom") is True:
            if not current.get("roomId") or str(current.get("creatorId") or "") in ("", "0", "-1"):
                raise NcmError("房间身份信息不全，保留绑定，稍后重新核实。")
            if (
                current["roomId"] != saved.get("roomId")
                or current["creatorId"] != await engine.my_uid()
            ):
                logger.info("[netease] 后台复核发现已换房或房主改变，取消恢复。")
                engine._host_dead = False
                await self._forget_room()
                if self._admin_chat:
                    await self._say_in(
                        self._admin_chat, "账号已进入其他房间，已停止自动接管。"
                    )
                return
            try:
                await engine.host_attach(current["roomId"], current["creatorId"],
                                         room_info=current.get("roomInfo"))
            except Exception:
                engine._host_dead = True
                raise
            self._room_id = current["roomId"]
            await self._persist_host()
            logger.info("[netease] 后台复核确认仍在原房，已启动心跳任务。")
        elif current.get("inRoom") is not False or current.get("roomId"):
            raise NcmError("房间状态不明确，暂不重建。")
        elif (not saved.get("displaced") and self._owner
              and self._c("auto_recreate_room", True)):
            if time.monotonic() < self._recreate_after:
                if self._logged_cooldown != self._recreate_after:
                    self._logged_cooldown = self._recreate_after
                    logger.info("[netease] 后台复核确认离房，重建冷却还剩约 %.0f 秒。",
                                max(0.0, self._recreate_after - time.monotonic()))
                return
            # 短时间连续失效时避免循环建房和重复发邀请。每次重试仍先复核账号。
            self._recreate_after = time.monotonic() + 60
            logger.info("[netease] 后台复核确认离房，开始重建房间。")
            await self._new_link(await engine.host_create())
        else:
            logger.info("[netease] 后台复核确认离房，不满足自动重建条件。")
            await self._forget_room()
            engine._host_dead = False

    async def _new_link(self, info):
        self._room_id = info["roomId"]
        self._ctx_cache = None
        self._last_song = ""
        await self._native.stop()
        await self._comp.stop()
        await self._kv_set("room_id", self._room_id)
        await self._persist_host()
        if self._owner:
            sent = await self._say_in(
                self._owner,
                "一起听已换房，点新链接进入：\n" + info["links"]["official"],
            )
            if sent:
                logger.info("[netease] 换房完成，新邀请已提交至绑定会话。")
            else:
                logger.warning("[netease] 换房完成，新邀请未能提交至绑定会话。")

    async def _maintenance(self):
        engine = self.engine
        if not self.client.logged_in:
            return
        if time.monotonic() >= self._auth_check:
            account = await self.client.account()
            if not account.get("loggedIn"):
                if self._admin_chat and not getattr(self, "_notified", False):
                    await self._say_in(
                        self._admin_chat, "网易云登录失效，请私聊发送 /ncm 扫码。"
                    )
                    self._notified = True
                self._auth_check = time.monotonic() + 300
                self._invalid = True
                await self._native.stop("网易云登录失效")
                self._comp.suspend()
            else:
                saved_uid = await self._kv_get("room_account", "")
                if saved_uid and str(account["userId"]) != saved_uid:
                    await engine.stop_host_loop()
                    await self._forget_room()
                    self.engine = engine = self._engine()
                self._notified = self._invalid = False
                self._auth_check = time.monotonic() + 1800
                engine._uid = str(account["userId"])
        if getattr(self, "_invalid", False):
            return
        if engine.host_lost:
            await self._native.stop()
            await self._recover()
            return
        room = self._room_id
        if not room:
            return
        if engine.is_host:
            action = await engine.idle_action()
            if action == "close" or (
                action == "rotate" and not self._c("auto_recreate_room", True)
            ):
                await engine.leave(room)
                await self._forget_room()
                engine._idle_closed = True
                return
            if action == "rotate":
                await self._new_link(await engine.host_rotate())
                return
        else:
            current = await engine.current_room()
            if not current["inRoom"] or current["roomId"] != room:
                self._misses += 1
                await self._native.stop("等待确认房间")
                self._comp.suspend()
                if self._misses >= 3:
                    owner = self._owner
                    await self._forget_room()
                    if owner:
                        await self._say_in(owner, "已离开一起听房间。")
                return
            self._misses = 0
        snap = await engine.snapshot(room)
        if not engine.is_host and snap.get("songId"):
            try:
                await engine.guest_report(room, snap)
            except NcmError:
                logger.debug("[netease] 本轮客人回执失败，下一轮重试")
            await self._kv_set("ncm_host_state", engine.export_state())
        if not self._owner:
            return
        presence = await engine.presence(snap)
        prev = self._comp.peer
        await self._comp.observe(snap, presence)
        if self._native.enabled:
            await self._native.sync(presence)
        if prev != self._comp.peer:
            self._ctx_cache = None
            if not self._c("companion_enabled", True):
                await self._push_text(
                    "对方加入了房间。" if self._comp.peer else "对方离开了房间。"
                )
        sid = str(snap.get("songId") or "")
        if sid and sid != self._last_song and not snap.get("hostUnknown"):
            self._ctx_cache = None
            self._last_song = sid
            if (
                self._c("auto_watch", False)
                and time.monotonic() >= self._broadcast_after
            ):
                self._broadcast_after = time.monotonic() + max(
                    0, int(self._c("auto_watch_interval", 25))
                )
                self._comp.spawn("换歌播报", self._push_watchers, snap)

    async def _watch_loop(self):
        runner = self._watch_task
        while self._watch_task is runner:
            delay = self.tick_seconds()
            self._recovery_event.clear()
            try:
                self._clean_media()
                async with self._room_lock:
                    await self._maintenance()
                self._failures = 0
            except Exception as exc:
                self._comp.suspend()
                await self._native.stop("房间维护待重试")
                self._failures = min(self._failures + 1, 5)
                delay = min(180, delay * (2**self._failures))
                logger.warning(
                    "[netease] 房间维护失败，%ss 后重试：%s", delay, type(exc).__name__
                )
            if self._watch_task is not runner:
                return
            # 房主丢失时打断常规轮询或长退避，仍由唯一维护任务在房间锁内复核。
            if self.engine.host_lost:
                delay = min(delay, 12)
            try:
                await asyncio.wait_for(self._recovery_event.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass
