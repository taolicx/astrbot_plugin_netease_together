"""重放接管时缺失播放队列、跨会话恢复与空房确认。"""
import asyncio
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch

from astrbot.api.event import AstrMessageEvent
from astrbot.api.star import Context

import main
from ncm_client import NcmError
from together import TogetherError


ACTIVE = {"inRoom": True, "roomInfo": {"roomId": "demo", "creatorId": "100", "chatRoomId": "chat"}}
ENDED = {"inRoom": False, "roomInfo": {}}
OLD = "other:FriendMessage:12"


class TakeoverTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        block = patch("aiohttp.ClientSession._request", side_effect=AssertionError("禁止联网"))
        self.addCleanup(block.stop)
        self.addCleanup(block.start().assert_not_called)
        self.p = main.NeteaseTogetherPlugin(Context(), {
            "data_dir": folder.name, "companion_enabled": False, "heartbeat_interval": 3,
        })
        self.addAsyncCleanup(self.p.terminate)
        self.e, self.c = self.p.engine, self.p.client
        self.c.set_cookie("MUSIC_U=stub")
        self.e._uid = "100"
        self.ev = AstrMessageEvent(umo="ces:FriendMessage:42")
        self.p._owner, self.p._room_id = OLD, "demo"
        self.p._admin_chat = OLD
        self.e._lost_room = {"roomId": "demo", "creatorId": "100", "createdAt": time.time()-25}
        self.e._host_dead = True
        self.p._kv.update(room_owner=OLD, room_id="demo", host_room=self.e._lost_room,
                          room_account="100", cookie="MUSIC_U=stub", watchers=["old"])
        self.p._auth_check = time.monotonic() + 120
        self.p._send_card = AsyncMock(return_value=True)
        self.c.together_status = AsyncMock(return_value=ACTIVE)
        self.c.host_room_snapshot = AsyncMock(return_value={"playlist": {}})
        self.c.host_heartbeat = AsyncMock(return_value={"code": 200})
        self.c.host_sync_list = AsyncMock()
        self.c.host_play_command = AsyncMock()
        self.c.host_room_end = AsyncMock()
        self.c.host_room_create = AsyncMock(return_value={"room_id":"newdemo","creator_id":"100"})

    async def command(self, s, event=None):
        ev = event or self.ev
        return "\n".join([r.payload async for r in self.p._dispatch_together(ev, s)])

    async def ack(self):
        for _ in range(80):
            if self.e._last_beat:
                break
            await asyncio.sleep(0.01)
        self.assertGreater(self.e._last_beat, 0)
        self.assertTrue(self.e.is_host)
        self.assertFalse(self.e._host_task.done())

    async def test_exact_sequence(self):
        await self.p._recover()
        await self.ack()
        task = self.e._host_task
        self.assertIn("暂未读全", self.e.queue_status())
        self.assertIn("已接管", await self.command("接管"))
        share = await self.command("建房")
        self.assertIn("已接管", share)
        self.assertEqual(share.splitlines()[-1], self.e.host_links()["official"])
        self.assertIs(self.e._host_task, task)
        self.assertEqual(self.e._beat_session, 1)
        self.assertEqual(self.p._owner, self.ev.unified_msg_origin)
        self.assertEqual(self.p._admin_chat, self.p._owner)
        self.assertEqual(self.p._kv["room_owner"], self.p._owner)
        self.assertEqual(self.p._kv["watchers"], [])
        self.assertEqual(self.p._kv["host_room"]["chatRoomId"], "chat")
        self.assertEqual(self.p._kv["host_room"]["createdAt"], self.e._lost_room["createdAt"])
        self.assertEqual(self.p._kv["room_id"], "demo")
        self.assertTrue(self.p._room_denied(AstrMessageEvent(umo=OLD)))
        self.c.host_room_create.assert_not_awaited()
        self.c.host_room_end.assert_not_awaited()
        self.c.host_sync_list.assert_not_awaited()
        self.p._send_card.assert_not_called()
        self.assertFalse(self.p.context.sent)

    async def test_startup_and_missing_playlist(self):
        self.e._host_dead = False
        self.p._owner = self.p._room_id = ""
        self.c.host_room_snapshot.return_value = {}
        self.c.account = AsyncMock(return_value={"loggedIn": True, "userId": "100"})
        self.e.presence = AsyncMock(return_value={"unknown": True})
        await self.p.initialize()
        await self.ack()
        self.assertEqual(self.e.host_room_id, "demo")
        self.assertEqual(self.p._owner, OLD)
        self.assertTrue(self.c.logged_in)
        self.c.host_room_create.assert_not_awaited()
        self.c.host_sync_list.assert_not_awaited()

    async def test_command_without_prior_recovery(self):
        self.assertIn("已接管", await self.command("接管"))
        await self.ack()
        self.assertFalse(self.e.host_lost)
        self.assertEqual(self.p._owner, self.ev.unified_msg_origin)
        self.c.host_room_end.assert_not_awaited()

    async def test_snapshot_timeout_does_not_block_host(self):
        self.c.host_room_snapshot.side_effect = asyncio.TimeoutError()
        self.assertIn("已接管", await self.command("接管"))
        await self.ack()
        self.assertIn("暂未读全", self.e.queue_status())
        self.c.host_sync_list.assert_not_awaited()

    async def test_bad_queue_cannot_be_replaced(self):
        await self.p._recover()
        await self.ack()
        for playlist in [None, {}, {"displayList": None}, {"displayList": ["abc"]}]:
            self.c.host_room_snapshot.return_value = {"playlist": playlist}
            with self.assertRaises(TogetherError):
                await self.e.host_set_song("102")
            with self.assertRaises(TogetherError):
                await self.e.host_clear_list()
            with self.assertRaises(TogetherError):
                await self.e.host_step(True)
        self.c.host_sync_list.assert_not_awaited()
        self.c.host_play_command.assert_not_awaited()
        self.assertTrue(self.e.is_host)

    async def test_real_queue_later_recovers(self):
        await self.p._recover()
        await self.ack()
        self.c.host_room_snapshot.return_value = {"playlist": {"displayList": {"result": ["101", "102"]}}}
        await self.e.host_beat()
        self.assertEqual(self.e.queue_status(), "已同步")
        self.assertEqual(self.e.host_state()["songIds"], ["101", "102"])
        self.c.host_room_snapshot.return_value = {}
        await self.e.host_beat()
        self.assertIn("暂未读全", self.e.queue_status())
        self.assertEqual(self.e.host_state()["songIds"], ["101", "102"])
        self.c.host_sync_list.assert_not_awaited()

    async def test_same_room_duplicate_takeovers(self):
        result = await asyncio.gather(self.command("接管"), self.command("接管"))
        self.assertTrue(all("已接管" in s for s in result))
        await self.ack()
        self.assertEqual(self.e._beat_session, 1)
        self.c.host_room_create.assert_not_awaited()

    async def test_admin_consent_required(self):
        for ev in [AstrMessageEvent(umo="ces:GroupMessage:42"),
                   AstrMessageEvent(umo="ces:FriendMessage:42", role="member")]:
            self.assertNotIn("已接管", await self.command("接管", ev))
        self.c.together_status.assert_not_called()
        self.assertEqual(self.p._owner, OLD)

    async def test_different_creator_must_not_move_binding(self):
        self.c.together_status.return_value = {"inRoom":True, "roomInfo":{"roomId":"demo","creatorId":"200"}}
        self.assertIn("不是房主", await self.command("接管"))
        self.assertEqual(self.p._owner, OLD)
        self.assertFalse(self.e.is_host)
        self.c.host_room_end.assert_not_awaited()

    async def test_double_empty_expired_binding(self):
        self.c.together_status.return_value = ENDED
        self.assertIn("已清除旧房间绑定", await self.command("接管"))
        self.assertEqual(self.c.together_status.await_count, 2)
        self.assertFalse(self.p._owner)
        self.assertFalse(self.p._kv["room_id"])
        self.assertFalse(self.p._kv["host_room"])
        self.assertFalse(self.e.host_lost)
        self.assertEqual(self.p._kv["cookie"], "MUSIC_U=stub")
        self.assertTrue(self.c.logged_in)
        self.c.host_room_end.assert_not_awaited()
        self.c.host_room_create.assert_not_awaited()
        self.assertIn("建房成功", await self.command("建房"))
        self.c.host_room_create.assert_awaited_once()
        self.assertEqual(self.e.host_room_id, "newdemo")

    async def test_transient_empty_then_alive(self):
        self.c.together_status.side_effect = [ENDED, ACTIVE]
        self.assertIn("已接管", await self.command("接管"))
        await self.ack()
        self.c.host_room_create.assert_not_awaited()

    async def test_transient_empty_then_unclear(self):
        self.c.together_status.side_effect = [ENDED, NcmError("offline")]
        self.assertNotIn("已清除", await self.command("接管"))
        self.assertEqual(self.p._owner, OLD)
        self.assertEqual(self.p._kv["room_id"], "demo")
        self.assertTrue(self.e.host_lost)

    async def test_unknown_room_status_is_not_absence(self):
        for state in [{}, {"inRoom":True,"roomInfo":{"roomId":"demo"}},
                      {"inRoom":False,"roomInfo":{"roomId":"conflict"}}]:
            self.c.together_status.return_value = state
            self.assertIn("保留原绑定", await self.command("接管"))
            self.assertEqual(self.p._owner, OLD)
        self.assertTrue(self.e.host_lost)

    async def test_conflicts_never_stop_existing_heartbeat(self):
        await self.p._recover()
        await self.ack()
        task = self.e._host_task
        with self.assertRaises(TogetherError):
            await self.e.host_attach("another", "100", room_info={"roomId":"wrong"})
        self.assertIs(task, self.e._host_task)
        self.assertEqual(self.e.host_room_id, "demo")
        self.assertFalse(task.done())

    async def test_cancel_simultaneous_heartbeat_ack(self):
        # 模拟 3.11 中 wait_for 在收到取消时同时拿到请求结果。
        pending = asyncio.Event()

        async def overlap(coro, timeout):
            coro.close()
            pending.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return {"code": 200}

        with patch("asyncio.wait_for", overlap):
            await self.p._recover()
            await pending.wait()
            original = self.e._host_task
            stop = asyncio.create_task(self.e.stop_host_loop())
            done, _ = await asyncio.wait([stop], timeout=1.0)
            if not done:
                original.cancel()
                await stop
                self.fail("旧心跳未退出")
            self.assertTrue(original.done())
            self.assertEqual(self.e._beat_count, 0)
            self.assertIsNone(self.e._host_task)

    async def test_cancel_simultaneous_watch_wakeup(self):
        pending = asyncio.Event()
        self.p._maintenance = AsyncMock()

        async def overlap(coro, timeout):
            coro.close()
            pending.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return True

        with patch("asyncio.wait_for", overlap):
            original = self.p._watch_task = asyncio.create_task(self.p._watch_loop())
            await pending.wait()
            stop = asyncio.create_task(self.p._cancel("_watch_task"))
            done, _ = await asyncio.wait([stop], timeout=1.0)
            if not done:
                self.p._watch_task = None
                original.cancel()
                await stop
                self.fail("旧维护任务未退出")
            self.assertTrue(original.done())
            self.p._maintenance.assert_awaited_once()
