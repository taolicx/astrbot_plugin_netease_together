"""网易云「一起听」房间引擎（纯 HTTP）。

原项目 ``netease-listen-together-mcp`` 的桌面端方案靠 CDP 驱动客户端内部 action；
这里复刻的是 ``VPS-HTTP.md`` 里那条在 Linux/VPS 上验证过的纯 HTTP 路线：

1. ``play/invitation/accept`` 接受邀请（作为被邀请方进房）
2. ``sync/playlist/get`` 反复读取房间快照（当前歌、列表、版本号、播放状态）
3. ``sync/list/command/report`` 发送 ``ADD``，让房间列表里出现目标歌曲
4. ``play/command/report`` 发送 ``GOTO`` / ``PLAY`` / ``PAUSE`` / ``PROGRESS``

最容易踩的坑（原文档明确写了两遍）：
- ``version`` 必须把**自己账号**那一项 +1，不能原样复用服务器返回值，否则服务器返回 200
  但另一端的客户端认为列表是旧的，不会重新同步。
- ``commandInfo`` 是「表单里再放一段 JSON 字符串」，不能把字段平铺到表单外层。
- ``ADD`` 之后要等另一端同步，再发 ``GOTO``。

顺带把「当前听到第几句」做出来：房间快照里只有 ``progress`` 快照，没有本地伺服时钟，
所以这里用「客户端序号 + 首次观察到的时间戳」自己推一个单调时钟，误差在 1 秒量级，
足够定位歌词行。
"""

from __future__ import annotations

import asyncio
import os
import sys
import time
from typing import Any, Dict, List, Optional

_PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
if _PLUGIN_DIR not in sys.path:
    sys.path.insert(0, _PLUGIN_DIR)

try:  # 正常情况：AstrBot 以包的形式加载插件
    from . import ncm_client as nc
except ImportError:  # 兜底：插件目录被当作独立模块加载
    import ncm_client as nc  # type: ignore


class TogetherError(Exception):
    """一起听操作失败（房间不在、房间失活、对端未同步等）。"""


class TogetherEngine:
    """把 HTTP 接口组合成「人话级」动作。"""

    def __init__(
        self, client: nc.NcmClient, logger: Any = None, heartbeat_interval: float = 3.0,
        room_max_age: float = 1680.0,
        auto_advance: bool = False,
    ) -> None:
        self.client = client
        self.logger = logger
        self.heartbeat_interval = max(2.0, float(heartbeat_interval or 3.0))
        # 房间硬寿命 30 分钟（服务端 effectiveDurationMs=1800000，心跳续不了），
        # 默认 28 分钟时主动换房，避免对方在正听着的时候被服务端踢出去。
        self.room_max_age = max(0.0, float(room_max_age or 0))
        self._rotation_notice: Optional[Dict[str, Any]] = None
        self._rotation_warned = False
        # 没人听的时候不要 24 小时空转开房：空闲超过 idle_grace 就让房间自然结束
        self.last_activity = time.time()
        self.idle_grace = 900.0
        self._idle_closed = False
        # 每隔多久跟服务端对一次账（对方切歌只有服务端知道）
        self.status_sync_interval = 15.0
        self._last_status_sync = 0.0
        self._last_presence: Dict[str, Any] = {}
        self._nicks: Dict[str, str] = {}  # uid -> 昵称，presence 见过就记住
        # 进房后把播放进度对齐到房间当前位置（手机端默认从 0:00 开始，会差一句歌词）
        self.join_sync_progress = True
        # 自动进下一首：默认关闭。
        # 实测结论——对方在手机上按暂停，服务端 playCommand 仍然是 PLAY，
        # 也就是说「暂停」是纯本地操作、不上报。本地时钟一旦拿来推歌，
        # 就会在人家暂停的时候偷偷往后切（真机上已经出过这事）。
        # 手机自己会一首首放下去，机器人只该在你让它切的时候才切。
        self.auto_advance = bool(auto_advance)
        self._uid: Optional[str] = None
        self._clock: Dict[str, Dict[str, Any]] = {}
        # 房主最后一次真实播放命令（机器人自己的命令不算），用它当「实际在放」的唯一事实
        self._host_cmd: Dict[str, Dict[str, Any]] = {}
        # 刚下发、房主端还没确认的命令：这段时间里的回执会把它顶掉，必须让路
        self._pending: Dict[str, Any] = {}
        self._lyric_cache: Dict[str, Dict[str, Any]] = {}
        # 房主模式（自己建房）状态；None 表示当前不是房主
        self._host: Optional[Dict[str, Any]] = None
        self._host_dead = False
        self._host_task: Optional[asyncio.Task] = None

    # -- 基础 -------------------------------------------------------------- #
    async def my_uid(self) -> str:
        if self._uid:
            return self._uid
        account = await self.client.account()
        uid = str(account.get("userId") or "")
        if not uid:
            raise TogetherError("Cookie 无效或已过期，先重新登录。")
        self._uid = uid
        return uid

    async def current_room(self) -> Dict[str, Any]:
        """看账号当前挂在哪个房间。"""
        status = await self.client.together_status()
        room = status.get("roomInfo") or {}
        return {
            "inRoom": status.get("inRoom") and bool(room.get("roomId")),
            "roomId": str(room.get("roomId") or ""),
            "creatorId": str(room.get("creatorId") or ""),
            "roomInfo": room,
        }

    async def join(self, room_id: str, inviter_id: str) -> Dict[str, Any]:
        room_id = str(room_id or "").strip()
        inviter_id = str(inviter_id or "").strip()
        # 房间号官方有两种形态：纯数字，或 375045eb…_1795972160 这种长串（自建房就是后者）
        import re as _re

        if not _re.fullmatch(r"[A-Za-z0-9_\-]{4,80}", room_id):
            raise TogetherError("房间号格式不对，应该是邀请链接里 roomId= 后面那一串。")
        if not inviter_id.isdigit():
            raise TogetherError("邀请人 ID 必须是纯数字（对方的网易云账号 ID）。")
        data = await self.client.together_accept(room_id, inviter_id)
        # 接受后立刻读一次快照，确认真的进房了
        snapshot = await self.snapshot(room_id)
        if not snapshot.get("songId") and not snapshot.get("ids"):
            raise TogetherError(
                "接口返回成功但房间是空的，邀请可能已失效（一起听房间需要对方保持在线）。"
            )
        # 进房瞬间对方往往已经播了一半，而手机端从 0:00 开始放——差一句歌词。
        # 报一条 GOTO 把进度对齐到房间当前位置。
        if self.join_sync_progress:
            song_id = str(snapshot.get("songId") or "")
            elapsed = float(snapshot.get("elapsed") or 0)
            if song_id and elapsed > 5 and snapshot.get("playStatus") == "PLAY":
                try:
                    await self.client.together_report_play(
                        room_id,
                        {
                            "commandType": "GOTO",
                            "progress": int(elapsed * 1000),
                            "formerSongId": "-1",
                            "targetSongId": song_id,
                            "playStatus": "PLAY",
                            "clientSeq": int(time.time() * 1000),
                        },
                    )
                    snapshot = await self.snapshot(room_id)
                except Exception as exc:
                    if self.logger is not None:
                        try:
                            self.logger.debug("[netease] 进房对齐进度失败: %s", exc)
                        except Exception:
                            pass
        return {"roomId": room_id, "snapshot": snapshot, "raw": data}

    # -- 房间快照 ---------------------------------------------------------- #
    async def snapshot(self, room_id: str) -> Dict[str, Any]:
        """读取并归一化房间状态，同时推进本地播放时钟。"""
        host = bool(self._host) and str(self._host.get("roomId")) == str(room_id)
        if host:
            data = await self.client.host_room_snapshot(room_id)
        else:
            data = await self.client.together_room_state(room_id)
        return await self._normalize(room_id, data, host=host)

    async def _normalize(
        self, room_id: str, data: Dict[str, Any], host: bool = False
    ) -> Dict[str, Any]:
        play = dict(data.get("playCommand") or {})
        playlist = data.get("playlist") or {}
        room_info0 = data.get("roomInfo") or {}

        # ---- 谁才是「现在真的在放」的判据 ----
        # playCommand 只是「最后一条命令」。如果最后一条是机器人自己发的，
        # 房主手机没执行时它并不等于现实（实测：bot 报了 22 分钟的下一首，
        # 主人耳朵里一直是上一首）。所以记住房主最后一次真实命令，用它当事实。
        # 注意：sync/playlist/get 的返回里根本没有 roomInfo，如果这时去读
        # self._host.creatorId（可能是别的房间/自己建房时留下的），就会把房主认成
        # 机器人自己，把主人的真实命令误判成「别人的命令」。只在本房间确实由我
        # 托管时才用本地记录，否则一律以命令里的 anotherUid 为准。
        host_uid = str(room_info0.get("creatorId") or "")
        if not host_uid and self._host and str(self._host.get("roomId") or "") == str(room_id):
            host_uid = str(self._host.get("creatorId") or "")
        if not host_uid:
            # anotherUid 是「对方」，会随作者翻转——作者是房主时它就是我。
            # 所以先认出自己是谁，再取「非我的那个」当房主。
            me_uid = str(self._uid or "")
            if not me_uid:
                try:
                    me_uid = str(await self.my_uid() or "")
                except Exception:
                    me_uid = ""
            author = str(play.get("userId") or "")
            other = str(play.get("anotherUid") or "")
            host_uid = author if (author and author != me_uid) else (
                other if (other and other != me_uid) else ""
            )
        cmd_user_raw = str(play.get("userId") or "")
        # 记下「对方最后一次真实命令」的时刻：这段窗口内绝不自己切歌、不自己造进度
        try:
            me_for_echo = str(self._uid or "")
            if cmd_user_raw and me_for_echo and cmd_user_raw != me_for_echo:
                self._partner_cmd_ts = time.time()
        except Exception:
            pass
        cmd_type_raw = str(play.get("commandType") or "").upper()
        my_cmd_song = ""
        my_cmd_age = -1.0
        host_unknown = False
        # 我们自己发的「回执」不是命令：每 8 秒一条 PROGRESS，userId 也是我，
        # 但它的内容就是房间现状，不能据此认为「房主没在动」。
        me_now = str(self._uid or "")
        is_echo = bool(
            me_now
            and cmd_user_raw == me_now
            and cmd_type_raw in ("PROGRESS", "SYNC", "HEARTBEAT")
        )
        # 我自己发的切歌指令，只要房间里已经是那首歌，它就是现实——
        # 否则会一直拿「房主上一条命令」当答案，出现「说切到起风了，
        # 下一行却显示还在放上一首」的自相矛盾。
        pending_now = dict(getattr(self, "_pending", None) or {})
        pending_confirmed = bool(
            pending_now
            and str(pending_now.get("song") or "") == str(play.get("targetSongId") or "")
            and time.time() - float(pending_now.get("ts") or 0) < 120
        )
        if is_echo or pending_confirmed:
            pass  # 直接按房间现状处理
        elif host_uid and cmd_user_raw and cmd_user_raw != host_uid and not host:
            # 这条命令不是房主发的 → 不能当事实用。
            # 但「我才是房主」时（host=True）恰恰相反：对方手机才是真正在放歌的那台，
            # 它的命令就是事实，绝不能拿我本地记的那条去覆盖它——
            # 之前就是在这里把主人真实在放的歌换成了机器人自己记的歌。
            my_cmd_song = str(play.get("targetSongId") or "")
            try:
                seq_raw = int(play.get("serverSeq") or 0)
            except (TypeError, ValueError):
                seq_raw = 0
            if seq_raw > 10 ** 12:
                my_cmd_age = max(0.0, time.time() - seq_raw / 1000.0)
            remembered = self._host_cmd.get(room_id)
            if not remembered:
                host_unknown = True
            if remembered:
                play["targetSongId"] = remembered["song"]
                play["playStatus"] = remembered["status"]
                play["progress"] = remembered["progress"]
                play["serverSeq"] = remembered["serverSeq"]
                play["commandType"] = remembered["type"] or play.get("commandType")
                play["userId"] = host_uid
                play["formerSongId"] = ""
                play["clientSeq"] = 0
            else:
                # 从没见过房主的命令：退回「被跳过的那首」，它至少是房主真在放的
                former = str(play.get("formerSongId") or "")
                if former:
                    play["targetSongId"] = former
                    play["userId"] = host_uid
                    play["formerSongId"] = ""
                    play["clientSeq"] = 0
        elif host_uid and cmd_user_raw == host_uid:
            try:
                self._host_cmd[room_id] = {
                    "song": str(play.get("targetSongId") or ""),
                    "status": str(play.get("playStatus") or "PLAY").upper(),
                    "progress": play.get("progress") or 0,
                    "serverSeq": int(play.get("serverSeq") or 0),
                    "type": str(play.get("commandType") or ""),
                }
            except (TypeError, ValueError):
                pass

        raw_cmd = {
            "song": str(play.get("targetSongId") or ""),
            "type": str(play.get("commandType") or "").upper(),
            "status": str(play.get("playStatus") or "").upper(),
            "progress": int(play.get("progress") or 0),
            "seq": int(play.get("serverSeq") or 0),
            "user": str(play.get("userId") or ""),
        }

        raw_items = playlist.get("displayList")
        if isinstance(raw_items, dict):
            raw_items = raw_items.get("result")
        if not isinstance(raw_items, list):
            raw_items = playlist.get("list") or playlist.get("songs") or []
        ids: List[str] = []
        for item in raw_items:
            if isinstance(item, dict):
                song_id = item.get("songId") or item.get("id")
            else:
                song_id = item
            if song_id:
                ids.append(str(song_id))

        target = str(play.get("targetSongId") or play.get("songId") or "")
        seq = int(play.get("clientSeq") or 0)
        server_seq = int(play.get("serverSeq") or 0)
        cmd_user = str(play.get("userId") or "")
        cmd_type = str(play.get("commandType") or "")
        play_status = str(play.get("playStatus") or "").upper()
        progress = play.get("progress")
        try:
            progress = float(progress)
        except (TypeError, ValueError):
            progress = 0.0
        # progress 是毫秒（房主和进房方都是）。用歌曲时长当标尺归一成秒：
        # 毫秒值一定是秒值的 1000 倍，拿 duration 一比就知道该不该除。
        meta = await self.song_meta(target) if target else None
        duration_sec = float((meta or {}).get("duration") or 0) / 1000.0
        if progress > 0 and duration_sec and progress > duration_sec + 5:
            progress = progress / 1000.0
        elif not duration_sec and progress > 3600:
            progress = progress / 1000.0

        versions = [
            dict(item) for item in (playlist.get("version") or []) if isinstance(item, dict)
        ]
        play_mode = str(playlist.get("playMode") or "ORDER_LOOP")

        # ---- 本地时钟 ----
        # 真实状态就在 playCommand 里：谁发的（userId）、什么动作（commandType/playStatus）、
        # 停在第几秒（progress）。它是「最后一条命令」的静态记录，不会自己走，
        # 所以要靠 进度 + 时间 推算当前位置；一旦来新命令（serverSeq 变），以新命令为准。
        now = time.time()
        clock = self._clock.get(room_id)
        changed = (
            clock is None
            or clock.get("song") != target
            or (server_seq and clock.get("serverSeq") != server_seq)
            or (not server_seq and clock.get("seq") != seq)
        )
        if changed:
            base = max(0.0, progress)
            # serverSeq 是服务端受理那条命令的毫秒时间戳。播放中拿它当基准时间，
            # 算出来的位置就是精确的（而不是从「我第一次读到」开始数，那样会滞后）。
            ts = now
            if (play_status or "") == "PLAY" and server_seq > 10 ** 12:
                ts = min(now, server_seq / 1000.0)
            clock = {
                "seq": seq,
                "serverSeq": server_seq,
                "song": target,
                "base": base,
                "ts": ts,
                "status": play_status or "PLAY",
                "cmdUser": cmd_user,
                "cmdType": cmd_type,
            }
            self._clock[room_id] = clock
        else:
            if play_status and play_status != clock.get("status"):
                # 同一条命令的状态变了（少见，但别忽略）
                clock["status"] = play_status
            elapsed_now = clock["base"]
            if clock.get("status") == "PLAY":
                elapsed_now += max(0.0, now - clock["ts"])
            # 同一条命令里远端报了更靠后的进度，说明对方在拖进度条（但没发新命令）
            if progress > elapsed_now + 2.0:
                clock["base"] = progress
                clock["ts"] = now
        if host and self._host:
            self._host["status"] = clock["status"]
        elapsed = clock["base"]
        if clock["status"] == "PLAY":
            elapsed += max(0.0, now - clock["ts"])

        room_info = data.get("roomInfo") or {}
        song: Optional[Dict[str, Any]] = None
        if target:
            song = await self.song_meta(target)
        duration = float((song or {}).get("duration") or 0) / 1000.0
        if duration <= 0:
            duration = 0.0
        # 播过尾了（对方暂停在结尾、或命令很久之前的 PLAY）就压在时长上，别显示 4:31/3:56
        if duration and elapsed > duration:
            elapsed = duration

        index = ids.index(target) if target in ids else 0

        # ---- 陪听状态：房间里到底有没有第二个人 ----
        me = str((self._host or {}).get("creatorId") or "") or str(self._uid or "")
        if not me:
            try:
                me = str(await self.my_uid())
            except Exception:
                me = ""

        # 我（机器人）点过一首，但房主端没执行 → 只作为一句轻声说明，不当状态用
        self_command = bool(my_cmd_song)
        former_id = my_cmd_song
        former_song: Optional[Dict[str, Any]] = None
        if self_command and my_cmd_song and my_cmd_song != target:
            try:
                former_song = await self.song_meta(my_cmd_song)
            except Exception:
                former_song = None
        try:
            another_uid = str(int(play.get("anotherUid") or 0))
        except (TypeError, ValueError):
            another_uid = ""
        if another_uid in ("", "0"):
            another_uid = ""
        if another_uid and me and another_uid == me:
            another_uid = ""  # 服务端有时候把房主自己填进来，那不算「有人陪听」
        users = [
            {
                "userId": str(u.get("userId") or ""),
                "nickname": str(u.get("nickname") or ""),
                "avatar": str(u.get("avatarUrl") or ""),
            }
            for u in (room_info.get("roomUsers") or [])
            if isinstance(u, dict)
        ]
        for u in users:
            if u["userId"] and u["nickname"]:
                self._nicks[u["userId"]] = u["nickname"]  # 记住昵称，别把裸 ID 显示出去
        member_count = len(users) or (2 if another_uid else 1)
        partner = next(
            (u for u in users if u["userId"] and u["userId"] != me), None
        )
        if partner is None and another_uid:
            partner = {"userId": another_uid, "nickname": "", "avatar": ""}
        # playlist/get 里没有成员列表（房主模式和进房模式都是常态），但
        # 「最后一条命令是谁发的」本身就是证据：这条命令是从这个房间读出来的，
        # 发命令的人不是我就说明房间里有第二个人。
        if partner is None and cmd_user and me and cmd_user != me:
            partner = {"userId": cmd_user, "nickname": "", "avatar": ""}
            member_count = max(member_count, 2)
        # 再不行就用上一次 status/get 看到的成员（presence() 会存下来）
        if partner is not None and not partner.get("nickname") and self._last_presence:
            known = self._last_presence.get("partner") or {}
            if known.get("userId") == partner.get("userId"):
                partner = dict(partner)
                partner["nickname"] = known.get("nickname") or ""
        if partner is not None and not partner.get("nickname"):
            partner = dict(partner)
            uid = str(partner.get("userId") or "")
            partner["nickname"] = self._nicks.get(uid, "")
            if not partner["nickname"] and uid:
                try:
                    partner["nickname"] = await self.client.user_nickname(uid)
                except Exception:
                    partner["nickname"] = ""
                if partner["nickname"]:
                    self._nicks[uid] = partner["nickname"]
        if partner is None and self._last_presence:
            remembered = self._last_presence.get("partner") or {}
            if remembered.get("userId") and remembered["userId"] != me:
                partner = remembered
                member_count = max(member_count, 2)
        room_status = str(data.get("status") or "").upper()
        connected = room_status in ("CONNECTED", "PLAYING") or bool(another_uid)

        # 服务端只在有「播放命令」时才更新 playStatus。progress 是那条命令留下的
        # 位置，暂停时不会动（正好就是真实位置）；播放时只能按时间往后推算。
        seq_age = round(now - (seq / 1000.0), 1) if seq > 10 ** 12 else -1
        play_stale = bool(host and play_status == "PLAY")

        return {
            "roomId": str(room_id),
            "roomInfo": room_info,
            "creatorId": str(room_info.get("creatorId") or (self._host or {}).get("creatorId") or ""),
            "isHost": host,
            "songId": target,
            "song": song,
            "playStatus": clock["status"],
            "seq": seq,
            "elapsed": round(max(0.0, elapsed), 2),
            "duration": round(duration, 2),
            "ids": ids,
            "index": index,
            "total": len(ids),
            "versions": versions,
            "playMode": play_mode,
            # 有人在跟我一起听吗
            "together": bool(partner),
            "partner": partner or {},
            "partnerId": str((partner or {}).get("userId") or ""),
            "memberCount": member_count,
            "users": users,
            "roomStatus": room_status,
            "connected": connected,
            "playStale": play_stale,
            "seqAge": seq_age,
            "lastCommandBy": cmd_user,
            "lastCommandType": cmd_type,
            "lastCommandSeq": server_seq or seq,
            # 我（机器人）点过、但房主端没执行的那首，只用来轻声提一句
            "selfCommand": self_command,
            "selfCmdAge": round(my_cmd_age, 1),
            "playCmd": raw_cmd,
            "pendingSong": await self._pending_song(),
            "hostUnknown": host_unknown,
            "myCommandSongId": my_cmd_song,
            "formerSongId": former_id,
            "formerSong": former_song,
            "cmdUserId": cmd_user,
            "anotherFollowStatus": data.get("anotherFollowStatus"),
            "raw": data,
        }

    def export_state(self) -> Dict[str, Any]:
        """把「房主最后一次真实命令」存下来，重启后不至于丢真相。"""
        return {"host_cmd": self._host_cmd}

    def import_state(self, state: Optional[Dict[str, Any]]) -> None:
        if not isinstance(state, dict):
            return
        saved = state.get("host_cmd")
        if isinstance(saved, dict):
            for room, item in saved.items():
                if isinstance(item, dict) and item.get("song"):
                    self._host_cmd[str(room)] = item

    async def presence(self, snapshot: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """「谁在跟我一起听」。

        房主模式的 playlist/get 里没有 roomUsers，但有 playCommand.anotherUid；
        想要昵称就得再查一次 status/get。这里按需查，不做成每拍都查。
        """
        info: Dict[str, Any] = {}
        try:
            if self.is_host:
                data = await self.client.eapi("listen/together/status/get", {})
            else:
                data = await self.client.together_status()
        except Exception:
            data = {}
        room = (data or {}).get("data") if isinstance((data or {}).get("data"), dict) else (data or {})
        room_info = (room or {}).get("roomInfo") or {}
        users = [
            {
                "userId": str(u.get("userId") or ""),
                "nickname": str(u.get("nickname") or ""),
                "avatar": str(u.get("avatarUrl") or ""),
            }
            for u in (room_info.get("roomUsers") or [])
            if isinstance(u, dict)
        ]
        for u in users:
            if u["userId"] and u["nickname"]:
                self._nicks[u["userId"]] = u["nickname"]  # 记住昵称，别把裸 ID 显示出去
        me = str((self._host or {}).get("creatorId") or "") or str(self._uid or "")
        partner = next((u for u in users if u["userId"] and u["userId"] != me), None)
        info["users"] = users
        info["memberCount"] = len(users) or (1 if snapshot else 0)
        info["roomStatus"] = str((room or {}).get("status") or "")
        self._last_presence = info
        if partner:
            info["together"] = True
            info["partner"] = partner
            info["partnerId"] = partner["userId"]
            self.touch()  # 有人在听，别收摊
        elif snapshot is not None:
            info["together"] = bool(snapshot.get("together"))
            info["partner"] = snapshot.get("partner") or {}
            info["partnerId"] = snapshot.get("partnerId") or ""
        return info

    def _cache_put(self, key: str, value: Dict[str, Any], limit: int = 300) -> None:
        """有上限的小缓存。房间列表可能有几百首，不设上限跑久了会一直涨。"""
        self._lyric_cache[key] = value
        if len(self._lyric_cache) <= limit:
            return
        # 按时间戳淘汰最旧的一半，避免每次都做全量排序
        ordered = sorted(self._lyric_cache.items(), key=lambda kv: kv[1].get("ts") or 0)
        for old_key, _ in ordered[: max(1, len(ordered) // 2)]:
            if old_key != key:
                self._lyric_cache.pop(old_key, None)

    async def song_meta(self, song_id: str) -> Optional[Dict[str, Any]]:
        cached = self._lyric_cache.get("meta:" + str(song_id))
        if cached and time.time() - cached["ts"] < 86400:
            return cached["song"]
        try:
            song = await self.client.song_info(song_id)
        except nc.NcmError:
            return None
        if song:
            self._cache_put(
                "meta:" + str(song_id), {"ts": time.time(), "song": song}
            )
        return song

    # -- 列表同步 ---------------------------------------------------------- #
    async def _bump_versions(self, versions: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """把自己账号对应的 version +1；第一次参与则新增一条 version=1。"""
        uid = await self.my_uid()
        bumped = [dict(item) for item in versions]
        for item in bumped:
            if str(item.get("userId")) == uid:
                item["version"] = int(item.get("version") or 0) + 1
                return bumped
        bumped.append({"userId": int(uid), "version": 1})
        return bumped

    async def ensure_in_playlist(self, room_id: str, song_id: str) -> Dict[str, Any]:
        """目标歌不在房间列表里就发 ADD；返回最新快照。"""
        snapshot = await self.snapshot(room_id)
        target = str(song_id)
        if target in snapshot["ids"]:
            return snapshot
        anchor = snapshot["songId"] or (snapshot["ids"][0] if snapshot["ids"] else target)
        command = {
            "commandType": "ADD",
            "version": await self._bump_versions(snapshot["versions"]),
            "playMode": snapshot["playMode"],
            "anchorSongId": anchor,
            "anchorPosition": snapshot["index"],
            "randomList": [target],
            "displayList": [target],
        }
        try:
            await self.client.together_report_list(room_id, command)
        except Exception as exc:
            raise TogetherError(
                "往房间歌单里加歌没成功：{}".format(exc)
            ) from exc
        # 加歌是异步落库的：实测 1.5 秒内不一定生效，而 GOTO 一首「还不在列表里」
        # 的歌，服务端会返回 code 200 却完全不执行。所以必须轮询确认。
        deadline = time.time() + 8.0
        while time.time() < deadline:
            await asyncio.sleep(0.8)
            fresh = await self.snapshot(room_id)
            if target in fresh["ids"]:
                return fresh
        raise TogetherError(
            "往房间歌单里加这首没成功（等了 8 秒列表里还是没有它），"
            "所以切不过去。你在手机的一起听界面里把它加进来，我立刻就能控制。"
        )

    async def _pending_song(self) -> Optional[Dict[str, Any]]:
        """我刚点下去、还没被对端确认的那首——用来把话说清楚，而不是说「不知道」。"""
        pending = getattr(self, "_pending", None) or {}
        song_id = str(pending.get("song") or "")
        if not song_id:
            return None
        if time.time() - float(pending.get("ts") or 0) > 60:
            return None
        cache = getattr(self, "_room_meta", None) or {}
        for song in cache.get("meta") or []:
            if str(song.get("id")) == song_id:
                return song
        try:
            found = await self.client.song_detail([song_id])
        except Exception:
            found = []
        if found:
            return found[0]
        return {"id": song_id, "name": "", "artists": []}

    async def list_edit(
        self,
        room_id: str,
        action: str,
        song_id: str = "",
        position: int = 0,
        mode: str = "",
    ) -> Dict[str, Any]:
        """改房间歌单：删歌 / 清空 / 挪位 / 换播放模式。

        全部走 sync/list/command/report + playlistParam（REPLACE 全量覆盖）。
        DEL/REMOVE 实测无效——服务端返回 200 但列表不动，只有 REPLACE 真的生效，
        所以这里一律「算出目标列表 → 整体覆盖」，而不是发增量命令。
        """
        snapshot = await self.snapshot(room_id)
        ids = [str(x) for x in (snapshot.get("ids") or [])]
        if not ids and action not in (
            "insert", "插入", "插播", "插队", "next", "下一首"
        ):
            raise TogetherError("房间歌单是空的。")
        action = (action or "").strip().lower()
        play_mode = snapshot.get("playMode") or "ORDER_LOOP"
        # 空房间也要能插歌：先把 action 归一化，再判断列表空不空
        target_ids = list(ids)
        if action in ("remove", "del", "删", "删除"):
            sid = str(song_id or "").strip()
            if not sid:
                raise TogetherError("要删哪首？给我歌曲 ID。")
            if sid not in ids:
                raise TogetherError("这首不在房间歌单里：{}".format(sid))
            target_ids = [x for x in ids if x != sid]
        elif action in ("clear", "清空"):
            target_ids = []
        elif action in ("move", "拖", "移动"):
            sid = str(song_id or "").strip()
            if sid not in ids:
                raise TogetherError("这首不在房间歌单里：{}".format(sid))
            if position <= 0:
                raise TogetherError("目标位置从 1 开始。")
            target_ids = [x for x in ids if x != sid]
            target_ids.insert(min(position - 1, len(target_ids)), sid)
        elif action in ("insert", "插入", "插播", "插队", "next", "下一首"):
            sid = str(song_id or "").strip()
            if not sid:
                raise TogetherError("要插哪首？给我歌曲 ID。")
            # 已经在列表里就先摘掉，避免出现两个同 ID 导致 GOTO 定位到旧的
            target_ids = [x for x in ids if x != sid]
            cur = int(snapshot.get("index") or 0)
            pos = int(position or 0)
            if pos <= 0:
                # 默认插到当前这首后面：当前是 0-based cur，插到 1-based cur+2
                pos = cur + 2
            pos = max(1, min(pos, len(target_ids) + 1))
            target_ids.insert(pos - 1, sid)
        elif action in ("mode", "模式"):
            table = {
                "random": "RANDOM", "随机": "RANDOM",
                "order": "ORDER_LOOP", "顺序": "ORDER_LOOP",
                "single": "SINGLE_LOOP", "单曲": "SINGLE_LOOP",
            }
            play_mode = table.get((mode or "").strip().lower()) or ""
            if not play_mode:
                raise TogetherError("模式只能选 随机 / 顺序 / 单曲。")
        else:
            raise TogetherError("action 只能是 insert / remove / clear / move / mode。")

        versions = list(snapshot.get("versions") or [])
        try:
            me = str(await self.my_uid() or "")
        except Exception:
            me = ""
        if me:
            bumped = False
            for item in versions:
                if str(item.get("userId")) == me:
                    item["version"] = int(time.time() * 1000)
                    bumped = True
                    break
            if not bumped:
                versions = list(versions) + [{"userId": int(me), "version": int(time.time() * 1000)}]
        anchor_song = str(snapshot.get("songId") or "")
        if anchor_song and anchor_song not in target_ids:
            anchor_song = target_ids[0] if target_ids else ""
        command = {
            "commandType": "REPLACE",
            "version": versions,
            "playMode": play_mode,
            "anchorSongId": anchor_song,
            "anchorPosition": target_ids.index(anchor_song) if anchor_song in target_ids else 0,
            "randomList": target_ids,
            "displayList": target_ids,
        }
        await self.client.together_report_list(room_id, command)
        self._room_meta = None
        await asyncio.sleep(1.2)
        fresh = await self.snapshot(room_id)
        return {"ids": fresh.get("ids") or [], "snapshot": fresh, "playMode": play_mode}

    async def find_in_room(self, room_id: str, keyword: str) -> Optional[Dict[str, Any]]:
        """在房间现有歌单里按关键词找歌。

        为什么要这个：往房间歌单里加歌的接口被网易关了（网关层 HTTP 400），
        所以「点歌」能成立的唯一前提是这首本来就在房间的歌单里。
        房间列表有 219 首，用户随口点的歌大概率在里面——先在这儿找，
        找到就直接 GOTO，一次都不要碰那个被封的加歌接口。
        """
        keyword = str(keyword or "").strip()
        if not keyword:
            return None
        snapshot = await self.snapshot(room_id)
        ids = [str(i) for i in (snapshot.get("ids") or [])]
        if not ids:
            return None
        direct_id = keyword if keyword in ids else ""
        cache = getattr(self, "_room_meta", None)
        if (
            not cache
            or cache.get("room") != str(room_id)
            or cache.get("ids") != ids
            or time.time() - float(cache.get("ts") or 0) > 1800
        ):
            meta: List[Dict[str, Any]] = []
            for i in range(0, len(ids), 50):
                try:
                    meta.extend(await self.client.song_detail(ids[i : i + 50]))
                except Exception:
                    pass
            cache = {"room": str(room_id), "ids": ids, "ts": time.time(), "meta": meta}
            self._room_meta = cache
        meta = cache.get("meta") or []
        if direct_id:
            for song in meta:
                if str(song.get("id")) == direct_id:
                    return song
            return {"id": direct_id, "name": "歌曲 ID {}".format(direct_id), "artists": []}
        if not meta:
            return None
        import re as _re

        def _nk(text: str) -> str:
            return _re.sub(r"\s+", " ", str(text or "")).strip().casefold()

        kw = _nk(keyword)
        kw_parts = [x for x in _re.split(r"[\s/、,，]+", kw) if x]
        best = None
        for song in meta:
            name = _nk(song.get("name"))
            artists = _nk(" ".join(song.get("artists") or []))
            album = _nk(song.get("album"))
            hay = " ".join([name, artists, album])
            score = 0
            if kw == name:
                score = 100
            elif kw and kw in hay:
                score = 80
            elif kw_parts and all(part in hay for part in kw_parts):
                score = 60
            if score and (best is None or score > best[0]):
                best = (score, song)
        return best[1] if best else None

    async def guest_report(self, room_id: str, snapshot: Dict[str, Any]) -> bool:
        """以被邀请方身份回执，证明这一端在线——但只能原样回报房间的现状。

        踩过的坑（这版就是修它）：一开始拿「本地推算的播放时钟」当回执内容，
        于是用户点「下一首」后，下一轮回执照旧用上一首的歌名和进度上报，
        服务端把状态改回去，手机那边两秒后跳回上一首——用户看到的就是
        「切过去了，又弹回来」。暂停同理：回执带着旧的 PLAY，把暂停顶掉。

        所以这里的铁律：
          · 只回执 playCmd 里的原始字段，不做任何推算；
          · 命令刚发生（12 秒内）不回执，别抢在对方的命令前面；
          · 自己刚发过命令、房间还没跟上时不回执，别把自己的命令顶掉。
        """
        if self.is_host or not snapshot:
            return False
        # 关键：快照可能是几百毫秒前取的。切歌指令就落在这个缝里时，
        # 拿旧快照回报等于把刚切过去的歌又写回来（实测 +0.6 秒就弹回）。
        # 所以发之前再读一次房间，用最新的那条命令。
        try:
            raw = await self.client.together_room_state(room_id)
            latest = dict(raw.get("playCommand") or {})
        except Exception:
            latest = {}
        if latest.get("targetSongId"):
            snapshot = dict(snapshot)
            snapshot["playCmd"] = {
                "song": str(latest.get("targetSongId") or ""),
                "type": str(latest.get("commandType") or ""),
                "status": str(latest.get("playStatus") or "PLAY"),
                "progress": int(latest.get("progress") or 0),
                "seq": int(latest.get("serverSeq") or latest.get("clientSeq") or 0),
                "user": str(latest.get("userId") or ""),
            }
        cmd = snapshot.get("playCmd") or {}
        song_id = str(cmd.get("song") or "")
        if not song_id:
            return False
        seq = int(cmd.get("seq") or 0)
        age = time.time() - seq / 1000.0 if seq > 10 ** 12 else 999.0
        if age > 1800:
            return False  # 半小時沒動過，房間已經是死的，別再往上寫
        # 刚发过指令的 20 秒内一律不回执。手机端在后台时不会立刻采纳，
        # 此时房间里的 playCmd 还是旧的；照旧回报等于替手机确认「我还在这首」，
        # 服务端把旧状态广播回去，手机上就表现为「切走了两秒又弹回原位」。
        if time.time() < float(getattr(self, "_quiet_until", 0) or 0):
            return False
        pending = self._pending
        if pending:
            left = time.time() - float(pending.get("ts") or 0)
            if left < 20 and str(pending.get("song") or "") != song_id:
                return False  # 我的命令還沒被採納，別回執舊歌把它頂掉
        # 進度必須「自己往前走」：直接鏡像原始 progress 會把進度釘死，
        # 手機每 9 秒被拽回同一秒（實測卡在 5694ms 不動）。
        # 正確做法＝原始進度 + 從那條命令到現在的流逝時間，只增不減。
        base_progress = int(cmd.get("progress") or 0)
        status = str(cmd.get("status") or "PLAY")
        # 走的时间最多算 30 秒：手机端停报十几分钟后，一上报就把十分钟全加进去，
        # 进度会一路冲过整首歌（实测写到 781 秒，而这首歌只有 190 秒）。
        span = min(age, 30) if status == "PLAY" else 0
        progress_ms = base_progress + int(max(0.0, span) * 1000)
        # 进度永远不许越过曲尾，否则手机端会以为该切歌、来回跳
        # 只有「快照里的这首歌」和「实际要回报的歌」是同一首时，才谈得上按曲长夹一下
        song_obj = snapshot.get("song") or {}
        duration_ms = 0
        if str(snapshot.get("songId") or "") == song_id:
            duration_ms = int(song_obj.get("duration") or 0)
        if duration_ms and progress_ms > duration_ms - 1000:
            progress_ms = max(0, duration_ms - 1000)
        ok = True
        if self.logger is not None:
            try:
                self.logger.info(
                    "[netease] 回执 PROGRESS song={} progress={}ms status={} age={}s".format(
                        song_id, progress_ms, status, int(age)
                    )
                )
            except Exception:
                pass
        try:
            await self.client.together_report_play(
                room_id,
                {
                    "commandType": "PROGRESS",
                    "progress": progress_ms,
                    "formerSongId": "-1",
                    "targetSongId": song_id,
                    "playStatus": status,
                    "clientSeq": int(time.time() * 1000),
                },
            )
        except Exception as exc:
            ok = False
            if self.logger is not None:
                try:
                    self.logger.debug("[netease] 播放回执失败: %s", exc)
                except Exception:
                    pass
        try:
            versions = snapshot.get("versions") or {}
            if versions:
                await self.client.together_report_list(
                    room_id,
                    {
                        "commandType": "SYNC",
                        "version": versions,
                        "playMode": snapshot.get("playMode") or "",
                        "anchorSongId": song_id,
                        "anchorPosition": int(snapshot.get("index") or 0),
                        "displayList": [],
                    },
                )
        except Exception:
            pass
        return ok

    # -- 播放控制 ---------------------------------------------------------- #
    async def goto(
        self, room_id: str, song_id: str, allow_add: bool = True
    ) -> Dict[str, Any]:
        # 先立牌子再干活：加歌可能要几秒，这段时间里回执一旦插进来，
        # 就会把「旧歌 + 旧进度」写回房间，手机上表现为切过去又弹回来。
        self._pending = {"song": str(song_id), "ts": time.time(), "kind": "goto"}
        self._quiet_until = time.time() + 20
        target = str(song_id)
        if allow_add:
            snapshot = await self.ensure_in_playlist(room_id, target)
        else:
            snapshot = await self.snapshot(room_id)
            if target not in [str(value) for value in (snapshot.get("ids") or [])]:
                raise TogetherError("这首歌已不在房间列表里，请先刷新列表再切换。")
        former = str(snapshot["songId"] or "")
        seq = int(snapshot["seq"]) + 1
        if former == target:
            command = {
                "commandType": "PROGRESS",
                "progress": 0,
                "playStatus": "PLAY",
                "targetSongId": target,
                "clientSeq": seq,
            }
        else:
            command = {
                "commandType": "GOTO",
                "progress": 0,
                "playStatus": "PLAY",
                "formerSongId": former,
                "targetSongId": target,
                "clientSeq": seq,
            }
        await self.client.together_report_play(room_id, command)
        await asyncio.sleep(0.8)
        return await self.snapshot(room_id)

    async def set_playing(self, room_id: str, playing: bool) -> Dict[str, Any]:
        snapshot = await self.snapshot(room_id)
        if not snapshot["songId"]:
            raise TogetherError("房间里还没有歌，先「一起听 加 歌名」。")
        command = {
            "commandType": "PLAY" if playing else "PAUSE",
            "playStatus": "PLAY" if playing else "PAUSE",
            "progress": int(max(0.0, float(snapshot["elapsed"])) * 1000),
            "targetSongId": snapshot["songId"],
            "clientSeq": int(snapshot["seq"]) + 1,
        }
        self._pending = {
            "song": str(snapshot["songId"]),
            "ts": time.time(),
            "kind": "pause" if not playing else "resume",
        }
        self._quiet_until = time.time() + 20
        await self.client.together_report_play(room_id, command)
        await asyncio.sleep(0.6)
        return await self.snapshot(room_id)

    async def seek(self, room_id: str, seconds: float) -> Dict[str, Any]:
        snapshot = await self.snapshot(room_id)
        if not snapshot["songId"]:
            raise TogetherError("房间里还没有歌。")
        command = {
            "commandType": "PROGRESS",
            # 服务端要毫秒；发秒会变成 0.06 秒，手机上等于从头开始
            "progress": int(max(0.0, float(seconds)) * 1000),
            "playStatus": snapshot["playStatus"] or "PLAY",
            "targetSongId": snapshot["songId"],
            "clientSeq": int(snapshot["seq"]) + 1,
        }
        self._pending = {"song": str(snapshot["songId"]), "ts": time.time(), "kind": "seek"}
        self._quiet_until = time.time() + 20
        await self.client.together_report_play(room_id, command)
        await asyncio.sleep(0.6)
        return await self.snapshot(room_id)

    async def step(self, room_id: str, forward: bool) -> Dict[str, Any]:
        """在房间列表里前后翻一首（本地算下标，然后 GOTO）。"""
        snapshot = await self.snapshot(room_id)
        ids = snapshot["ids"]
        if not ids:
            raise TogetherError("房间列表是空的。")
        if len(ids) == 1:
            raise TogetherError("列表里只有一首歌，先「一起听 加 歌名」再切。")
        index = (snapshot["index"] + (1 if forward else -1)) % len(ids)
        return await self.goto(room_id, ids[index], allow_add=False)

    async def host_rotate(self) -> Optional[Dict[str, Any]]:
        """房间 30 分钟硬过期（心跳续不了），快到点了主动换一个新的。

        服务端建房时返回 effectiveDurationMs=1800000，实测第 30 分钟整房间必定消失，
        心跳一直在发也没用。所以到 28 分钟左右自己先结束、再建一个，
        把新链接推给订阅者——反正 30 分钟一到对方也一样会被踢出去。
        """
        old_room = self.host_room_id
        if not old_room:
            return None
        await self.stop_host_loop()
        try:
            await self.client.host_room_end(old_room)
        except Exception:  # 已经死了就算了
            pass
        self._host = None
        self._clock.pop(old_room, None)
        info = await self.host_create()
        self._rotation_notice = {
            "oldRoomId": old_room,
            "roomId": info["roomId"],
            "links": info["links"],
            "at": time.time(),
        }
        return self._rotation_notice

    def take_rotation(self) -> Optional[Dict[str, Any]]:
        """取一次「刚换过房间」的通知，取完清空（供上层推送用）。"""
        notice, self._rotation_notice = self._rotation_notice, None
        return notice

    def touch(self) -> None:
        """记一次「有人在用」。用于判断空闲能不能收摊。"""
        self.last_activity = time.time()

    async def _worth_keeping(self) -> bool:
        """到换房点时先问一句：现在真的有人在听吗？

        实测结论（2026-11）：
          · 房间里有第二个人（CONNECTED、2 人）→ 房间活过 30 分钟没问题，不需要换
          · 只有自己一个人挂着 → 第 30 分钟整房间必死，心跳救不了
        所以换房只针对「空房间」，有人在听就不动。
        """
        try:
            info = await self.presence()
        except Exception:
            info = {}
        return bool((info or {}).get("partner"))

    def take_rotation_warning(self, within: float = 150.0) -> bool:
        """剩余寿命进入 within 秒时返回 True 一次（提醒用），之后不再重复。"""
        if not self._host or self._rotation_warned:
            return False
        left = self.room_time_left
        if 0 < left <= within:
            self._rotation_warned = True
            return True
        return False

    @property
    def room_time_left(self) -> float:
        """当前房间还剩多少秒（30 分钟上限）。"""
        if not self._host:
            return 0.0
        created = float(self._host.get("createdAt") or 0)
        if not created:
            return 0.0
        return max(0.0, 1800.0 - (time.time() - created))

    async def leave(self, room_id: str) -> Dict[str, Any]:
        if self._host and str(self._host.get("roomId")) == str(room_id):
            await self.stop_host_loop()
            data = await self.client.host_room_end(room_id)
            self._host = None
        else:
            data = await self.client.together_end(room_id)
        self._clock.pop(room_id, None)
        return data

    # -- 房主模式：纯 HTTP 自己建房 ---------------------------------------- #
    # 这套接口全走 eapi 通道，所以 Linux / Docker / VPS 也能建房，
    # 不需要桌面客户端，也不需要 CDP。
    @property
    def is_host(self) -> bool:
        return bool(self._host)

    @property
    def host_room_id(self) -> str:
        return str((self._host or {}).get("roomId") or "")

    @property
    def host_lost(self) -> bool:
        """房间曾经建起来过、但心跳已经救不回来了（服务端判失效 / 被顶掉）。"""
        return bool(self._host_dead) and not self._host

    @property
    def idle_closed(self) -> bool:
        """房间是「没人听、到点自然收摊」结束的，不是故障。"""
        return bool(self._idle_closed) and not self._host

    def host_state(self) -> Dict[str, Any]:
        """给上层做 KV 持久化用的纯数据快照。"""
        if not self._host:
            return {}
        return {
            "roomId": self.host_room_id,
            "creatorId": str(self._host.get("creatorId") or ""),
            "chatRoomId": str(self._host.get("chatRoomId") or ""),
            "songIds": list(self._host.get("songIds") or []),
            "version": int(self._host.get("version") or 0),
            "songId": str(self._host.get("songId") or ""),
            "status": str(self._host.get("status") or "PLAY"),
            "durationMs": int(self._host.get("durationMs") or 0),
        }

    def restore_host(self, state: Dict[str, Any]) -> bool:
        """进程重启后把房主状态装回来（房间仍然有效的场景）。"""
        room_id = str((state or {}).get("roomId") or "")
        if not room_id:
            return False
        self._host = {
            "roomId": room_id,
            "creatorId": str(state.get("creatorId") or ""),
            "chatRoomId": str(state.get("chatRoomId") or ""),
            "songIds": [str(x) for x in (state.get("songIds") or [])],
            "version": int(state.get("version") or 0),
            "songId": str(state.get("songId") or ""),
            "status": str(state.get("status") or "PLAY"),
            "durationMs": int(state.get("durationMs") or 0),
            "createdAt": time.time(),
        }
        self._clock.pop(room_id, None)
        return True

    def host_links(self) -> Dict[str, str]:
        st = self._host or {}
        room_id = str(st.get("roomId") or "")
        creator = str(st.get("creatorId") or "")
        ids = list(st.get("songIds") or [])
        song = str(st.get("songId") or (ids[0] if ids else "0") or "0")
        return {
            "official": (
                "https://st.music.163.com/listen-together/share/"
                "?songId={}&roomId={}&inviterId={}".format(song, room_id, creator)
            ),
            "share": (
                "https://st.music.163.com/listen-together/multishare/index.html"
                "?roomId={}&inviterUid={}&isFLT=false".format(room_id, creator)
            ),
        }

    async def host_create(self) -> Dict[str, Any]:
        info = await self.client.host_room_create()
        room_id = str(info.get("room_id") or "")
        if not room_id:
            raise TogetherError("建房失败：服务端没有返回 roomId。")
        creator = str(info.get("creator_id") or "") or await self.my_uid()
        self._host = {
            "roomId": room_id,
            "creatorId": creator,
            "chatRoomId": str(info.get("chat_room_id") or ""),
            "songIds": [],
            "version": 0,
            "songId": "",
            "status": "PLAY",
            "durationMs": 0,
            "createdAt": time.time(),
        }
        self._clock.pop(room_id, None)
        self._host_dead = False
        self._rotation_warned = False
        try:
            snapshot = await self.host_refresh_playlist()
        except Exception:  # 空房间读快照可能报错，不影响建房本身
            snapshot = {"ids": [], "songId": ""}
        self.start_host_loop()
        return {
            "roomId": room_id,
            "creatorId": creator,
            "chatRoomId": str(info.get("chat_room_id") or ""),
            "alreadyInRoom": bool(info.get("already_in_room")),
            "songIds": list(snapshot.get("ids") or []),
            "links": self.host_links(),
        }

    async def host_attach(self, room_id: str, creator_id: str = "") -> Dict[str, Any]:
        """接管一个已经存在的自建房间（例如进程重启后）。"""
        self._host = {
            "roomId": str(room_id),
            "creatorId": str(creator_id or "") or await self.my_uid(),
            "chatRoomId": "",
            "songIds": [],
            "version": 0,
            "songId": "",
            "status": "PLAY",
            "durationMs": 0,
            "createdAt": time.time(),
        }
        self._clock.pop(str(room_id), None)
        snapshot = await self.host_refresh_playlist()
        self.start_host_loop()
        return {"roomId": str(room_id), "links": self.host_links(), "snapshot": snapshot}

    async def host_refresh_playlist(self) -> Dict[str, Any]:
        snapshot = await self.snapshot(self.host_room_id)
        if self._host is None:
            return snapshot
        ids = [str(x) for x in (snapshot.get("ids") or [])]
        self._host["songIds"] = ids
        versions = snapshot.get("versions") or []
        if versions:
            self._host["version"] = int(versions[0].get("version") or 0)
        if snapshot.get("songId"):
            self._host["songId"] = str(snapshot["songId"])
            self._host["durationMs"] = int(float(snapshot.get("duration") or 0) * 1000)
        return snapshot

    async def host_edit_list(
        self, mutate: Any, verify: Any, retries: int = 2
    ) -> List[str]:
        """读最新歌单 → mutate(ids) → 写回 → 回读 verify。

        房间歌单是两边共写的（对方手机一开就整批合并进来），所以任何改写都必须
        先读服务端最新列表、写完再回读确认，否则会把人家刚加的歌唱没。
        """
        if not self._host:
            raise TogetherError("当前不是房主，先把房间建起来：/一起听 建房")
        self.touch()
        room = self.host_room_id
        live: List[str] = []
        for _ in range(max(1, retries + 1)):
            try:
                fresh = await self.host_refresh_playlist()
                live = [str(x) for x in (fresh.get("ids") or [])]
            except Exception as exc:
                raise TogetherError(
                    "读取服务端最新歌单失败，没有修改房间列表。请稍后重试。"
                ) from exc
            wanted = [str(x) for x in (mutate(list(live)) or [])]
            version = int(time.time() * 1000)
            await self.client.host_sync_list(
                room, await self.my_uid(), wanted, version
            )
            self._host["songIds"] = list(wanted)
            self._host["version"] = version
            await asyncio.sleep(0.25)
            try:
                check = await self.host_refresh_playlist()
                live = [str(x) for x in (check.get("ids") or [])]
            except Exception as exc:
                raise TogetherError(
                    "歌单修改已提交，但无法读取服务端校验结果，暂不继续改写。"
                ) from exc
            if verify(live):
                self._host["songIds"] = list(live)
                return live
        raise TogetherError(
            "房间歌单修改多次后仍未通过服务端校验，请刷新房间列表后重试。"
        )

    async def host_remove_song(self, song_id: str) -> List[str]:
        """把一首歌从房间歌单里删掉（正在放的那首会连带切歌）。"""
        target = str(song_id)
        ids = await self.host_edit_list(
            lambda ids: [x for x in ids if x != target],
            lambda live: target not in live,
        )
        if str(self._host.get("songId") or "") == target and ids:
            await self.host_set_song(ids[0])
        return ids

    async def host_clear_list(self) -> List[str]:
        """清空房间歌单。"""
        return await self.host_edit_list(lambda ids: [], lambda live: not live)

    async def host_move_song(self, song_id: str, index: int) -> List[str]:
        """把一首歌拖到第 index 位（从 0 数）。"""
        target = str(song_id)

        def _move(ids: List[str]) -> List[str]:
            if target not in ids:
                return ids
            ids.remove(target)
            pos = max(0, min(int(index), len(ids)))
            ids.insert(pos, target)
            return ids

        return await self.host_edit_list(
            _move,
            lambda live: target in live
            and live.index(target) == max(0, min(int(index), len(live) - 1)),
        )

    async def host_set_mode(self, mode: str) -> str:
        """切播放模式：ORDER_LOOP / RANDOM / SINGLE_LOOP。"""
        mode = (mode or "").strip().upper()
        if mode not in ("ORDER_LOOP", "RANDOM", "SINGLE_LOOP"):
            raise TogetherError("播放模式只能是 ORDER_LOOP / RANDOM / SINGLE_LOOP。")
        ids = await self.host_edit_list(lambda ids: ids, lambda live: True)
        version = int(time.time() * 1000)
        await self.client.host_sync_list(
            self.host_room_id, await self.my_uid(), ids, version, play_mode=mode
        )
        self._host["playMode"] = mode
        return mode

    async def host_set_song(
        self, song_id: str, duration_ms: int = 0
    ) -> Dict[str, Any]:
        """把歌放进房间歌单并切过去（房主视角，等价「加歌 / 切歌」）。"""
        if not self._host:
            raise TogetherError("当前不是房主，先把房间建起来：/一起听 建房")
        self.touch()
        room = self.host_room_id
        target = str(song_id)
        former = str(self._host.get("songId") or "")
        # 关键：房间歌单是两边共写的。对方用手机进房后，他手机上的播放队列会整批
        # 合进房间里（实测一次进了 240 首），任何改写都必须先读服务端的最新列表，
        # 否则本地这份旧缓存一 REPLACE 就把人家刚加的歌全冲掉。
        try:
            fresh = await self.host_refresh_playlist()
            ids = [str(x) for x in (fresh.get("ids") or [])]
        except Exception as exc:
            raise TogetherError(
                "读取服务端最新歌单失败，没有修改列表或切歌。请稍后重试。"
            ) from exc
        if target not in ids:
            ids.append(target)
        # 歌单是两边共写的：写进去之后回读一次，被对方的列表覆盖了就补一次。
        # 窗口只有几百毫秒，但群里两个人同时点歌就一定会撞上。
        verified = False
        user_id = await self.my_uid()
        for attempt in range(3):
            version = int(time.time() * 1000)
            await self.client.host_sync_list(room, user_id, ids, version)
            self._host["songIds"] = list(ids)
            self._host["version"] = version
            await asyncio.sleep(0.25)
            try:
                check = await self.host_refresh_playlist()
            except Exception as exc:
                raise TogetherError(
                    "歌单写入后无法读取校验结果，没有发送切歌指令。"
                ) from exc
            live_ids = [str(x) for x in (check.get("ids") or [])]
            if target in live_ids:
                ids = live_ids
                verified = True
                break
            if attempt < 2:
                ids = live_ids
                if target not in ids:
                    ids.append(target)

        if not verified:
            raise TogetherError(
                "服务端尚未确认这首歌进入房间歌单，没有发送切歌指令。请检查房间后重试。"
            )

        command = "GOTO" if former and former != target else "PLAY"
        await self.client.host_play_command(
            room,
            command_type=command,
            progress=0,
            former_song_id=former or "-1",
            target_song_id=target,
            play_status="PLAY",
        )
        self._clock[room] = {
            "seq": int((self._clock.get(room) or {}).get("seq") or 0) + 1,
            "song": target,
            "base": 0.0,
            "ts": time.time(),
            "status": "PLAY",
        }
        self._host["songId"] = target
        self._host["status"] = "PLAY"
        self._host["durationMs"] = int(duration_ms or 0)
        await asyncio.sleep(0.5)
        return await self.snapshot(room)

    async def host_set_playing(self, playing: bool) -> Dict[str, Any]:
        if not self._host:
            raise TogetherError("当前不是房主：/一起听 建房")
        self.touch()
        room = self.host_room_id
        snapshot = await self.snapshot(room)
        if not snapshot.get("songId"):
            raise TogetherError("房间里还没有歌，先「/一起听 加 歌名」。")
        status = "PLAY" if playing else "PAUSE"
        await self.client.host_play_command(
            room,
            command_type=status,
            progress=int(float(snapshot.get("elapsed") or 0) * 1000),
            former_song_id=str(snapshot["songId"]),
            target_song_id=str(snapshot["songId"]),
            play_status=status,
        )
        clock = self._clock.get(room)
        if clock:
            clock["base"] = float(snapshot.get("elapsed") or 0)
            clock["ts"] = time.time()
            clock["status"] = status
        self._host["status"] = status
        await asyncio.sleep(0.4)
        return await self.snapshot(room)

    async def host_seek(self, seconds: float) -> Dict[str, Any]:
        if not self._host:
            raise TogetherError("当前不是房主：/一起听 建房")
        self.touch()
        room = self.host_room_id
        snapshot = await self.snapshot(room)
        if not snapshot.get("songId"):
            raise TogetherError("房间里还没有歌。")
        await self.client.host_play_command(
            room,
            command_type="PROGRESS",
            progress=int(max(0.0, float(seconds)) * 1000),
            former_song_id=str(snapshot["songId"]),
            target_song_id=str(snapshot["songId"]),
            play_status=str(snapshot.get("playStatus") or "PLAY"),
        )
        clock = self._clock.get(room)
        if clock:
            clock["base"] = max(0.0, float(seconds))
            clock["ts"] = time.time()
        await asyncio.sleep(0.4)
        return await self.snapshot(room)

    async def host_step(self, forward: bool) -> Dict[str, Any]:
        if not self._host:
            raise TogetherError("当前不是房主：/一起听 建房")
        self.touch()
        snapshot = await self.snapshot(self.host_room_id)
        ids = [str(x) for x in (snapshot.get("ids") or [])]
        if not ids:
            raise TogetherError("房间歌单是空的，先「/一起听 加 歌名」。")
        if len(ids) == 1:
            # 只有一首时「下一首」= 从头再放一遍，比报错好用
            return await self.host_set_song(ids[0])
        index = (int(snapshot.get("index") or 0) + (1 if forward else -1)) % len(ids)
        return await self.host_set_song(ids[index])

    def host_elapsed_ms(self) -> int:
        room = self.host_room_id
        clock = self._clock.get(room)
        if not clock:
            return 0
        elapsed = float(clock.get("base") or 0.0)
        if clock.get("status") == "PLAY":
            elapsed += max(0.0, time.time() - float(clock.get("ts") or 0))
        return int(max(0.0, elapsed) * 1000)

    async def host_sync_status(self) -> Dict[str, Any]:
        """问服务端要一次真实状态（在放哪首、播没播、放到哪）。

        本地时钟只是推算，对方在手机上暂停或自己切歌时，只有服务端知道。
        所以换歌前、以及每隔一段时间，都必须拿真实状态校正一次。
        """
        if not self._host:
            return {}
        try:
            snap = await self.snapshot(self.host_room_id)
        except Exception:
            return {}
        self._last_status_sync = time.time()
        return snap

    async def host_maybe_advance(self) -> bool:
        """播完了自动下一首——默认**关**，原因见 auto_advance 的注释。"""
        if not self.auto_advance:
            return False
        st = self._host
        if not st or str(st.get("status") or "PLAY") != "PLAY":
            return False
        song_id = str(st.get("songId") or "")
        if not song_id:
            return False
        duration = int(st.get("durationMs") or 0)
        if duration <= 0:
            meta = await self.song_meta(song_id)
            duration = int((meta or {}).get("duration") or 0)
            st["durationMs"] = duration
        if duration <= 0 or self.host_elapsed_ms() < duration + 500:
            return False
        # 到点了 —— 先核实：真的还在放、放的还是这首吗？
        snap = await self.host_sync_status()
        if snap:
            if str(snap.get("playStatus") or "") != "PLAY":
                return False
            if str(snap.get("songId") or "") != song_id:
                return False
        ids = [str(x) for x in (st.get("songIds") or [])]
        if len(ids) < 2:
            await self.host_set_song(song_id)
            return True
        index = ids.index(song_id) if song_id in ids else -1
        await self.host_set_song(ids[(index + 1) % len(ids)])
        return True

    def partner_active(self, window: float = 120.0) -> bool:
        """对方（真正在放歌的那台手机）最近有没有发过命令。"""
        ts = float(getattr(self, "_partner_cmd_ts", 0) or 0)
        return bool(ts) and (time.time() - ts) < window

    async def host_beat(self) -> Dict[str, Any]:
        if not self._host:
            raise TogetherError("当前没有自建房间。")
        # 每 15 秒跟服务端对一次账：对方暂停/切歌/拖进度，这里才反映得出来
        if time.time() - self._last_status_sync >= self.status_sync_interval:
            await self.host_sync_status()
        # 对方的手机在放歌时，绝不能用本地时钟自己切歌——那样会把人家的进度顶掉
        if not self.partner_active():
            await self.host_maybe_advance()

        song = self._host.get("songId") or 0
        status = str(self._host.get("status") or "PLAY")
        elapsed = self.host_elapsed_ms()

        # ---- 心跳只做回声 ----
        # 机器人放不出声音，它的 songId/进度全是本地推算出来的幻想。
        # 以前每 3 秒把这份幻想当心跳推上去，直接盖掉了主人手机上报的真歌，
        # 于是出现「bot 说在放 ♡⁺，主人耳朵里是另一首」。
        # 现在：每次心跳前先读服务端真实状态，原样报回去。
        try:
            snap = await self.snapshot(self.host_room_id)
            real = str(snap.get("songId") or "")
            if real:
                song = real
                status = str(snap.get("playStatus") or status or "PLAY")
                elapsed = int(max(0.0, float(snap.get("elapsed") or 0.0)) * 1000)
                self._host["songId"] = real
                self._host["status"] = status
                dur = int(float(snap.get("duration") or 0) * 1000)
                if dur:
                    self._host["durationMs"] = dur
        except Exception as exc:
            if self.logger is not None:
                self.logger.debug("[netease] 心跳回声取状态失败，按本地继续: %s", exc)

        return await self.client.host_heartbeat(
            self.host_room_id,
            song,
            status,
            elapsed,
        )

    def start_host_loop(self, interval: float = 0) -> None:
        if self._host_task and not self._host_task.done():
            return
        interval = float(interval or self.heartbeat_interval)
        try:
            loop = asyncio.get_event_loop()
            self._host_task = loop.create_task(self._host_loop(interval))
        except RuntimeError:  # pragma: no cover - 没有事件循环时（同步测试）跳过
            self._host_task = None

    async def stop_host_loop(self) -> None:
        task = self._host_task
        self._host_task = None
        if task and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: B014 - 取消即可
                pass

    async def host_alive(self) -> bool:
        """房间还活着吗。查询本身失败时不下结论（网络抖动不等于房间没了）。"""
        if not self._host:
            return False
        try:
            data = await self.client.eapi("listen/together/status/get", {})
        except Exception:
            return True
        body = (data or {}).get("data") or {}
        if not isinstance(body, dict):
            return True
        if not body.get("inRoom"):
            return False
        room = body.get("roomInfo") or {}
        live_id = str(room.get("roomId") or "")
        return (not live_id) or live_id == str(self.host_room_id)

    async def _host_loop(self, interval: float) -> None:
        # 心跳间隔 3 秒：lt-cli 里 heartBeatDuration 默认就是 3，
        # 太长房间会被判失活，太短纯属浪费。
        fails = 0
        try:
            while self._host:
                try:
                    await self.host_beat()
                    fails = 0
                    # 30 分钟硬过期：提前换房，别等对方被踢
                    if self.room_max_age:
                        age = time.time() - float(self._host.get("createdAt") or 0)
                        if age >= self.room_max_age:
                            if await self._worth_keeping():
                                # 有人在听 —— 房间能一直活下去，不用换
                                continue
                            # 空房间：到点必死，先看还有没有人刚在活动
                            if time.time() - self.last_activity > self.idle_grace:
                                if self.logger is not None:
                                    try:
                                        self.logger.info(
                                            "[netease] 房间到期且没人在听，收摊（不再自动重建）"
                                        )
                                    except Exception:
                                        pass
                                self._host = None
                                self._idle_closed = True
                                break
                            if self.logger is not None:
                                try:
                                    self.logger.info(
                                        "[netease] 房间挂了 {:.0f} 分钟，主动换新房间".format(age / 60)
                                    )
                                except Exception:
                                    pass
                            try:
                                await self.host_rotate()
                            except Exception as exc:
                                if self.logger is not None:
                                    try:
                                        self.logger.warning(
                                            "[netease] 换房失败: %s", exc
                                        )
                                    except Exception:
                                        pass
                            continue
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    fails += 1
                    if self.logger is not None:
                        try:
                            self.logger.warning("[netease] 一起听心跳失败: %s", exc)
                        except Exception:
                            pass
                    # 连续失败 5 次（约 15 秒）就别再空转了，房间大概率已经没了
                    if fails >= 5:
                        if self.logger is not None:
                            try:
                                self.logger.warning(
                                    "[netease] 一起听房间 {} 连续 5 次心跳失败，停止维持".format(
                                        self.host_room_id
                                    )
                                )
                            except Exception:
                                pass
                        self._host = None
                        self._host_dead = True
                        break
                await asyncio.sleep(max(2.0, float(interval)))
        except asyncio.CancelledError:
            pass

    # -- 歌词定位 ---------------------------------------------------------- #
    async def lyric_timeline(self, song_id: str) -> List[Any]:
        key = "lrc:" + str(song_id)
        cached = self._lyric_cache.get(key)
        if cached and time.time() - cached["ts"] < 3600:
            return cached["timeline"]
        data = await self.client.lyric(song_id)
        timeline = nc.parse_lrc(data.get("lyric") or "")
        if timeline:
            self._cache_put(key, {"ts": time.time(), "timeline": timeline})
        return timeline

    async def current_lyric(self, room_id: str, span: int = 6) -> Dict[str, Any]:
        snapshot = await self.snapshot(room_id)
        song_id = snapshot["songId"]
        if not song_id:
            raise TogetherError("房间里还没有歌。")
        timeline = await self.lyric_timeline(song_id)
        window = nc.lyric_window(timeline, snapshot["elapsed"], span=span)
        snapshot["lyrics"] = window
        snapshot["hasLyric"] = bool(window)
        return snapshot
