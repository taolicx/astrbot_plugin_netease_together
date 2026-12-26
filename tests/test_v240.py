"""Windows 及跨平台离线回归，不连接网易云或模型服务。"""

import asyncio
import inspect
import io
import os
import re
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "tests" / "_stub"), str(ROOT)]
from astrbot.api.event import AstrMessageEvent as Event
from astrbot.api.star import Context
import card_render
import main
from ncm_client import NcmError
from together import TogetherError


async def results(gen):
    return [item.payload async for item in gen]


def snap(sid="101", pos=0, status="PLAY"):
    return {
        "songId": sid,
        "song": {"name": "歌" + sid, "artists": ["甲"]},
        "elapsed": pos,
        "playStatus": status,
        "ids": [sid],
        "duration": 200,
        "roomId": "R001",
        "index": 0,
    }


HERE = {"partner": {"userId": "202", "nickname": "小雨"}}


class TestRelease(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=ROOT.parent)
        self.addCleanup(self.tmp.cleanup)
        self.cfg = {
            "data_dir": self.tmp.name,
            "companion_enabled": False,
            "let_llm_speak": False,
        }
        self.p = main.NeteaseTogetherPlugin(Context(), self.cfg)
        self.ev = Event(umo="test:FriendMessage:1")
        self.ev.stop_event = lambda: None
        self.p._owner = self.ev.unified_msg_origin
        self.p._room_id = "R001"
        self.p._auth_check = time.monotonic() + 500
        self.p.client.set_cookie("MUSIC_U=stub")
        self.e = self.p.engine
        self.p.client.lyric = AsyncMock(return_value={})
        self.e._uid = "100"
        self.e.snapshot = AsyncMock(return_value=snap())
        self.e.presence = AsyncMock(return_value=HERE)
        self.c = self.p._comp
        self.addAsyncCleanup(self.p.terminate)

    def host(self):
        self.e._host = {
            "roomId": "R001",
            "creatorId": "100",
            "createdAt": time.time() - 1801,
        }

    async def test_hot_loop_and_unknown_presence(self):
        self.host()
        self.e.host_beat = AsyncMock()
        sleep = AsyncMock(side_effect=[None, None, asyncio.CancelledError()])
        with patch("asyncio.sleep", sleep):
            await self.e._host_loop(3)
        self.assertEqual(self.e.host_beat.await_count, 3)
        self.assertEqual(sleep.await_count, 3)
        for call in sleep.await_args_list:
            self.assertAlmostEqual(call.args[0], 3, delta=0.3)
        self.assertEqual(await self.e.idle_action(), "")
        self.e._last_presence_check = 0
        self.e.presence.return_value = {"unknown": True}
        self.assertEqual(await self.e.idle_action(), "")

    async def test_recovery_with_broadcast_off(self):
        self.e._host_dead = True
        self.e._lost_room = {"roomId": "R001", "creatorId": "100"}
        self.e.current_room = AsyncMock(return_value={"inRoom": False})
        self.e.client.host_room_create = AsyncMock(
            return_value={"room_id": "R002", "creator_id": "100"}
        )
        self.e.start_host_loop = lambda: None
        await self.p._maintenance()
        self.assertEqual(self.p._kv["host_room"]["roomId"], "R002")
        self.assertEqual(self.p.context.sent[0][0], self.p._owner)

    async def test_transient_room_lookup_does_not_create(self):
        self.e._lost_room = {"roomId": "R001", "creatorId": "100"}
        self.p.client._api_post = AsyncMock(return_value={"code": 503})
        self.e._host_dead = True
        self.e.client.host_room_create = AsyncMock()
        with self.assertRaises(NcmError):
            await self.p._maintenance()
        self.e.client.host_room_create.assert_not_awaited()

    async def test_no_duplicate_creation(self):
        self.e.current_room = AsyncMock(return_value={"inRoom": True, "roomId":"R002", "creatorId":"100"})
        self.e.client.host_room_create = AsyncMock(
            return_value={"room_id": "R002", "creator_id": "100"}
        )
        self.e.start_host_loop = lambda: None
        await asyncio.gather(*[self.p._create_room(self.ev) for _ in range(2)])
        self.assertEqual(self.e.client.host_room_create.await_count, 1)

    async def test_no_takeover_of_foreign_room(self):
        self.e.client.host_room_create = AsyncMock(
            return_value={"room_id": "R003", "already_in_room": True}
        )
        with self.assertRaises(TogetherError):
            await self.p._create_room(self.ev)
        self.assertFalse(self.e.is_host)
        self.assertIsNone(self.e._host_task)

    async def test_guest_reports_without_subscription(self):
        self.e.current_room = AsyncMock(return_value={"inRoom": True, "roomId": "R001"})
        self.e.guest_report = AsyncMock()
        await self.p._maintenance()
        self.e.guest_report.assert_awaited_once()
        self.assertEqual(self.p.context.sent, [])

    async def test_empty_playlist_does_not_end_room(self):
        self.host()
        self.e.snapshot.return_value = {"ids": []}
        await self.p._maintenance()
        self.assertEqual(self.p._room_id, "R001")

    async def test_bound_room_access(self):
        self.host()
        for event in (
            Event(role="member", sender_id="88", umo=self.p._owner),
            Event(umo="other:Group:3"),
        ):
            req = SimpleNamespace(system_prompt="original")
            await self.p.inject_room_context(event, req)
            self.assertEqual(req.system_prompt, "original")
            for cmd in (
                "链接",
                "状态",
                "订阅",
                "房间",
                "卡片",
                "歌词",
                "记忆",
                "下一首",
            ):
                out = await results(self.p._dispatch_together(event, cmd))
                self.assertNotIn("R001", str(out))
                self.assertNotIn("https:", str(out))
            self.assertNotIn("歌101", await self.p.tool_together_now(event))
        self.e.snapshot.assert_not_awaited()

    async def test_viewer_and_controller_do_not_gain_account_rights(self):
        self.cfg.update(room_viewers=["88"], room_controllers=["89"])
        viewer = Event(role="member", sender_id="88", umo=self.p._owner)
        controller = Event(role="member", sender_id="89", umo=self.p._owner)
        self.assertIn("歌101", await self.p.tool_together_now(viewer))
        self.assertTrue(self.p._deny_write(viewer))
        self.assertIsNone(self.p._deny_write(controller))
        self.assertTrue(self.p._deny_private_read(controller))
        self.assertNotIn(
            "https:", str(await results(self.p._dispatch_together(controller, "链接")))
        )
        self.assertIn("管理员", await self.p.tool_together_leave(controller))
        self.assertIn("管理员", await self.p.tool_logout(controller))

    async def test_confirm_requires_same_admin_and_private_chat(self):
        self.p._set_pending(self.p._pending_key(self.ev), "profile", {}, "")
        self.p._apply_pending = AsyncMock(return_value="done")
        for ev in [
            Event("确认"),
            Event("确认", sender_id="2", umo=self.p._owner),
            Event("确认", role="member", umo=self.p._owner),
        ]:
            self.assertEqual(await results(self.p.cmd_confirm_write(ev)), [])
        self.p._apply_pending.assert_not_awaited()
        self.ev.message_str = "确认"
        self.assertEqual(await results(self.p.cmd_confirm_write(self.ev)), ["done"])

    async def test_quick_pause_uses_host(self):
        self.host()
        self.ev.message_str = "暂停"
        handlers = [
            fn
            for _, fn in inspect.getmembers(self.p, inspect.ismethod)
            if re.search(getattr(fn, "__regex__", "(?!)"), "暂停")
        ]
        self.assertEqual(handlers, [self.p.cmd_quick])
        self.e.host_set_playing = AsyncMock(return_value=snap(status="PAUSE"))
        await results(handlers[0](self.ev))
        self.e.host_set_playing.assert_awaited_once_with(False)

    async def test_account_reset_and_restart(self):
        self.host()
        self.cfg["cookie"] = "MUSIC_U=old"
        self.p._kv["room_id"] = "R001"
        await results(self.p._dispatch_ncm(self.ev, ("logout", "")))
        self.assertFalse(self.p.engine.is_host)
        self.assertIsNone(self.p.engine._uid)
        self.assertFalse(self.p._kv["room_id"])
        reboot = main.NeteaseTogetherPlugin(
            Context(), dict(self.cfg, cookie="MUSIC_U=old")
        )
        reboot._kv = self.p._kv
        self.addAsyncCleanup(reboot.terminate)
        with patch.dict(os.environ, NETEASE_COOKIE="MUSIC_U=other"):
            await reboot.initialize()
        self.assertFalse(reboot.client.logged_in)
        self.assertIsNotNone(reboot._watch_task)

    async def test_invalid_login_preserves_previous_account(self):
        candidate = self.p._client("MUSIC_U=unverified")
        candidate.account = AsyncMock(return_value={"loggedIn": False})
        reply = await self.p._validate(candidate, self.ev)
        self.assertNotIn("成功", reply)
        self.assertTrue(self.p.client.logged_in)
        self.assertEqual(self.e._uid, "100")

    async def test_qr_text_fallback_still_polls_and_checks_identity(self):
        candidate = self.p._client()
        candidate.qrcode_create = AsyncMock(
            return_value={"url": "https://example.org/", "key": "abc"}
        )
        candidate.qrcode_check = AsyncMock(return_value={"code": 803})
        with (
            patch.object(self.p, "_client", return_value=candidate),
            patch.object(self.p, "_make_qr_image", return_value=""),
            patch("asyncio.sleep", AsyncMock()),
        ):
            answer = await self.p.tool_login_qr(self.ev)
            self.assertNotIn("https:", answer)
            await self.p._qr_task
        candidate.qrcode_check.assert_awaited_once_with("abc")
        self.assertIn("未切换", self.p.context.sent[-1][1].chain[0].text)

    async def test_logout_blocks_late_qr(self):
        self.p._qr_task = asyncio.create_task(asyncio.sleep(30))
        task = self.p._qr_task
        await self.p.tool_logout(self.ev)
        self.assertTrue(task.cancelled())
        self.assertFalse(self.p.client.logged_in)

    async def test_memory_pause_disconnect_peer_scope_and_clear(self):
        for t in (0, 12, 24):
            await self.c.observe(snap(pos=t), HERE, t)
        await self.c.observe(snap(pos=24, status="PAUSE"), HERE, 36)
        await self.c.observe(snap(pos=24), HERE, 50)
        await self.c.observe(snap(pos=36), HERE, 62)
        await self.c.observe(snap(pos=99), HERE, 300)
        await self.c.liked(self.ev, "101")
        for action in ["记忆", "日报", "周报"]:
            out = await self.c.report(self.ev, action)
            self.assertIn("36 秒", out)
            self.assertIn("1 次", out)
        self.assertIn("红心", await self.p.tool_listening_memory(self.ev))
        other = Event(umo="test:FriendMessage:2")
        self.assertNotIn("歌101", await self.p.tool_listening_memory(other))
        await self.c.observe(snap("102"), {"partner": {"userId": "303"}}, 310)
        self.assertNotIn("歌101", await self.c.report(self.ev, "记忆"))
        await self.c.report(self.ev, "清除记忆", "确认")
        self.assertNotIn("歌102", await self.c.report(self.ev, "记忆"))

    async def test_proactive_chat_limits_and_stale_result(self):
        self.cfg.update(
            companion_enabled=True, chat_chance=100, chat_cooldown=0, chat_daily_limit=1
        )
        self.c.generate = AsyncMock(return_value="欢迎回来")
        await self.c.observe(snap(), HERE)
        await self.c.tasks["陪听"]
        await self.c.observe(snap("102"), HERE)
        await self.c.tasks["陪听"]
        self.assertEqual(len(self.p.context.sent), 1)
        self.assertEqual(self.p.context.sent[0][0], self.p._owner)
        self.cfg["chat_daily_limit"] = 3
        await self.c.chat(self.c.serial - 1, "换歌", "歌101")
        self.assertEqual(len(self.p.context.sent), 1)

    async def test_queue_selection_is_constrained(self):
        self.host()
        await self.c.observe(snap(), HERE)
        self.c.generate = AsyncMock(return_value="2")
        self.p.client.daily_recommend = AsyncMock(
            return_value=[{"id": "101"}, {"id": "201"}, {"id": "301"}]
        )
        self.e.host_edit_list = AsyncMock(return_value=["101", "301"])
        out = await self.p.tool_choose_next(self.ev, "开心")
        self.assertIn("下一首", out)
        insert, verify = self.e.host_edit_list.await_args.args
        self.assertEqual(insert(["101", "302"]), ["101", "301", "302"])
        self.assertTrue(verify(["101", "301"]))
        self.c.generate.return_value = "998"
        await self.c.choose(self.c.serial, False)
        self.e.host_edit_list.assert_awaited_once()

    async def test_playlist_is_private_and_idempotent(self):
        self.p.client.playlist_create = AsyncMock(return_value={"id": "888"})
        self.p.client.playlist_add_songs = AsyncMock()
        await self.c.observe(snap(), HERE)
        self.p.client.playlist_create.assert_not_awaited()
        await self.c.report(self.ev, "共同歌单")
        await self.c.report(self.ev, "共同歌单")
        self.assertTrue(self.p.client.playlist_create.await_args.args[1])
        self.p.client.playlist_add_songs.assert_awaited_once_with("888", ["101"])

    def test_qr_and_selective_cleanup(self):
        path = self.p._make_qr_image("https://example.org/")
        self.assertTrue(path, "二维码未生成，请检查 qrcode 和 Pillow 依赖。")
        image = Path(path)
        self.assertEqual(image.read_bytes()[:4], b"\x89PNG")
        other = image.parent / "other.png"
        other.touch()
        for path in (image, other):
            os.utime(path, (time.time() - 5000,) * 2)
        self.p._clean_at = 0
        self.p._clean_media()
        self.assertFalse(image.exists())
        self.assertTrue(other.exists())

    @unittest.skipUnless(
        sys.platform == "win32"
        and Path(os.getenv("WINDIR", "C:/Windows"), "Fonts", "msyh.ttc").exists(),
        "此机器没有微软雅黑",
    )
    async def test_windows_card(self):
        self.assertTrue(card_render._find_font())
        img = card_render.render_card("https://example.org/", "云端中文邀请")
        self.assertEqual(card_render.Image.open(io.BytesIO(img)).size, (900, 640))
        font = card_render._font(24)
        self.assertNotEqual(bytes(font.getmask("网")), bytes(font.getmask("易")))

    async def test_duplicate_instance_blocked_until_shutdown(self):
        first = main.NeteaseTogetherPlugin(Context(), self.cfg)
        second = main.NeteaseTogetherPlugin(Context(), self.cfg)
        self.addAsyncCleanup(second.terminate)
        self.addAsyncCleanup(first.terminate)
        with patch.dict(os.environ, NETEASE_COOKIE=""):
            await first.initialize()
            with self.assertRaises(TogetherError):
                await second.initialize()
            await first.terminate()
            await second.initialize()
        self.assertIsNotNone(second._watch_task)

    async def test_restore_same_live_host_after_restart(self):
        self.e._host_dead = True
        self.e._lost_room = {"roomId": "R001", "creatorId": "100", "createdAt": 5}
        self.e.current_room = AsyncMock(
            return_value={"roomId": "R001", "creatorId": "100", "inRoom": True}
        )
        from unittest.mock import Mock

        self.e.start_host_loop = Mock()
        await self.p._recover()
        self.e.start_host_loop.assert_called_once()
        self.assertEqual(self.e.host_state()["createdAt"], 5)

    async def test_rotate_after_recent_activity(self):
        self.host()
        self.e.presence.return_value = {"users": [{"userId": "100"}]}
        self.p.client.host_room_end = AsyncMock()
        self.p.client.host_room_create = AsyncMock(
            return_value={"room_id": "R002", "creator_id": "100"}
        )
        self.e.start_host_loop = lambda: None
        await self.p._maintenance()
        self.assertEqual(self.p._room_id, "R002")
        self.p.client.host_room_end.assert_awaited_once_with("R001")

    async def test_auth_expiry_notifies_admin_once(self):
        self.p._admin_chat = "test:FriendMessage:admin"
        self.p.client.account = AsyncMock(return_value={"loggedIn": False})
        for _ in range(2):
            self.p._auth_check = 0
            await self.p._maintenance()
        self.assertEqual([x[0] for x in self.p.context.sent], [self.p._admin_chat])

    async def test_login_success_switches_identity_and_clears_old_binding(self):
        candidate = self.p._client("MUSIC_U=new")
        candidate.account = AsyncMock(return_value={"loggedIn": True, "userId": "99"})
        self.assertIn("成功", await self.p._validate(candidate, self.ev))
        self.assertEqual(self.p._owner, "")
        self.assertNotEqual(self.p.engine, self.e)
        self.assertTrue(self.p.client.logged_in)
        self.assertFalse(self.p._kv["cookie_cleared"])

    async def test_guest_cannot_edit_via_model(self):
        self.e.list_edit = AsyncMock()
        response = await self.p.tool_together_edit_list(self.ev, "clear")
        self.assertIn("客人", response)
        self.e.list_edit.assert_not_awaited()

    async def test_automatic_dj_keeps_user_queue(self):
        self.host()
        self.cfg.update(auto_dj=True)
        self.e.snapshot.return_value["ids"].append("102")
        self.p.client.daily_recommend = AsyncMock()
        await self.c.observe(snap(), HERE)
        await self.c.tasks["选歌"]
        self.p.client.daily_recommend.assert_not_awaited()

    async def test_reboot_memory_and_disconnected_time(self):
        await self.c.observe(snap(), HERE, 0)
        await self.c.observe(snap(pos=12), HERE, 12)
        await self.c.observe(snap(pos=20), {"unknown": True}, 20)
        await self.c.observe(snap(pos=25), HERE, 25)
        await self.c.stop()
        self.assertIn("12 秒", await self.c.report(self.ev, "记忆"))

    async def test_provider_persona_and_cooldown(self):
        self.cfg.update(companion_enabled=True, chat_chance=100, chat_cooldown=300)
        provider = SimpleNamespace(
            text_chat=AsyncMock(return_value=SimpleNamespace(completion_text="嗨"))
        )
        self.p.context.get_using_provider = lambda _: provider
        self.p.context.persona_manager = SimpleNamespace(
            get_default_persona_v3=AsyncMock(return_value={"prompt": "人设"})
        )
        await self.c.observe(snap(), HERE)
        await self.c.tasks["陪听"]
        await self.c.observe(snap("105"), HERE)
        await self.c.tasks["陪听"]
        provider.text_chat.assert_awaited_once()
        self.assertEqual(provider.text_chat.await_args.kwargs["system_prompt"], "人设")

    async def test_old_owner_not_trusted_on_migration(self):
        self.p._kv.update(
            cookie="MUSIC_U=stub",
            room_id="R001",
            room_owner="old:Group:3",
            host_room={"roomId": "R001", "creatorId": "100"},
        )
        self.e.current_room = AsyncMock(return_value={"inRoom": False})
        self.e.host_create = AsyncMock()
        self.p._owner = ""
        await self.p.initialize()
        self.e.host_create.assert_not_awaited()
        self.assertEqual(self.p._owner, "")
        self.assertFalse(self.p.context.sent)

    async def test_wrong_account_cannot_restore_room(self):
        self.e._lost_room = {"roomId": "R001", "creatorId": "233"}
        self.e._host_dead = True
        self.e.host_attach = AsyncMock()
        await self.p._recover()
        self.e.host_attach.assert_not_awaited()
        self.assertEqual(self.p._owner, "")

    async def test_skip_preference_and_disabled_memory(self):
        for i, sid in enumerate(["101", "102", "101", "103"]):
            await self.c.observe(snap(sid), HERE, i * 8)
        self.assertIn("常切走：歌101", await self.c.report(self.ev, "记忆"))
        self.cfg.update(memory_enabled=False)
        await self.c.observe(snap("104"), HERE, 38)
        self.assertEqual(self.p._kv[self.c.key]["plays"], 4)

    async def test_private_report_commands(self):
        await self.c.observe(snap(), HERE)
        for cmd in ("记忆", "日报", "周报"):
            self.ev.message_str = "/一起听 " + cmd
            self.assertIn("歌101", str(await results(self.p.cmd_together(self.ev))))
        self.assertIn(
            "确认", str(await results(self.p._dispatch_together(self.ev, "清除记忆")))
        )
        self.assertIn(
            "已清除",
            str(await results(self.p._dispatch_together(self.ev, "清除记忆 确认"))),
        )

    async def test_model_reuses_room_if_snapshot_fails(self):
        self.host()
        self.e.current_room = AsyncMock(return_value={"inRoom": True, "roomId":"R001", "creatorId":"100"})
        self.e.snapshot.side_effect = NcmError("offline")
        self.p._send_card = AsyncMock(return_value=False)
        self.ev.send = AsyncMock()
        result = await self.p.tool_together_create(self.ev)
        self.ev.send.assert_awaited_once()
        delivered = self.ev.send.await_args.args[0].chain[0].text
        self.assertEqual(delivered, self.e.host_links()["official"])
        self.assertIn("R001", delivered)
        self.assertNotIn("https:", result)
        self.p._send_card.assert_not_called()

    async def test_shared_playlist_auto_sync(self):
        self.cfg["auto_playlist"] = True
        self.p.client.playlist_create = AsyncMock(return_value={"id": "777"})
        self.p.client.playlist_add_songs = AsyncMock()
        await self.c.observe(snap(), HERE, 9)
        await self.c.tasks["同步歌单"]
        self.p.client.playlist_add_songs.assert_awaited_once_with("777", ["101"])
