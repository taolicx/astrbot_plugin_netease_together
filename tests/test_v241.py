"""v2.4.1 的故障回归。真实 HTTP 被拦截，所有身份及房间均为测试数据。"""

import sys
import tempfile
import time
import unittest
from copy import deepcopy
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "tests" / "_stub"), str(ROOT)]
from astrbot.api.event import AstrMessageEvent
from astrbot.api.star import Context

import main
from ncm_client import NcmError
from together import TogetherError

HERE = {"partner": {"userId": "202", "nickname": "小雨"}}
ROOM = "R001"


def snap(sid="101", pos=0, status="PLAY"):
    return {
        "roomId": ROOM,
        "songId": sid,
        "song": {"id": sid, "name": "歌" + sid, "artists": ["甲"]},
        "elapsed": pos,
        "playStatus": status,
        "ids": ["101", "102"],
        "duration": 200,
        "index": 0,
    }


class TestPatch(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        deny = patch(
            "aiohttp.ClientSession._request", side_effect=AssertionError("禁止联网")
        )
        http = deny.start()
        self.addCleanup(deny.stop)
        self.addCleanup(http.assert_not_called)
        tmp = tempfile.TemporaryDirectory(dir=ROOT.parent)
        self.addCleanup(tmp.cleanup)
        self.ev = AstrMessageEvent(umo="test:FriendMessage:11")
        self.ev.stop_event = lambda: None
        self.p = main.NeteaseTogetherPlugin(
            Context(),
            {"data_dir": tmp.name, "companion_enabled": False, "let_llm_speak": False},
        )
        self.addAsyncCleanup(self.p.terminate)
        self.e, self.c, self.api = self.p.engine, self.p._comp, self.p.client
        self.api.set_cookie("MUSIC_U=stub")
        self.e._uid = "100"
        self.e._host = {
            "roomId": ROOM,
            "creatorId": "100",
            "songIds": ["101", "102"],
            "songId": "101",
            "createdAt": time.time(),
        }
        await self.p._bind(self.ev, ROOM)
        self.api.host_sync_list = AsyncMock()
        self.api.host_play_command = AsyncMock()
        self.e.presence = AsyncMock(return_value=HERE)

    async def command(self, text):
        self.ev.message_str = "/一起听 " + text
        return "\n".join([x.payload async for x in self.p.cmd_together(self.ev)])

    async def test_missing_or_partial_queue_never_replaced(self):
        for playlist in [
            None,
            {},
            {"displayList": {}},
            {"displayList": None},
            {"displayList": [101, {}]},
            {"list": ["101", ""]},
            {"songs": "101"},
            {"displayList": {"result": [True]}},
        ]:
            with self.subTest(playlist=playlist):
                self.api.eapi = AsyncMock(
                    return_value={"code": 200, "data": {"playlist": playlist}}
                )
                for operation in [
                    self.e.host_set_song("303"),
                    self.e.host_clear_list(),
                    self.e.host_set_mode("RANDOM"),
                    self.e.host_step(True),
                ]:
                    with self.assertRaises(TogetherError):
                        await operation
                self.assertEqual(self.e.host_state()["songIds"], ["101", "102"])
        self.api.host_sync_list.assert_not_awaited()
        self.api.host_play_command.assert_not_awaited()

    async def test_empty_queue_can_receive_first_song(self):
        empty = {"playlist": {"displayList": {"result": []}}}
        full = {"playlist": {"displayList": {"result": [{"songId": 303}]}}}
        self.api.host_room_snapshot = AsyncMock(side_effect=[empty, full, full])
        with patch("asyncio.sleep", AsyncMock()):
            await self.e.host_set_song("303")
        self.api.host_sync_list.assert_awaited_once()
        self.assertEqual(self.api.host_sync_list.await_args.args[2], ["303"])
        self.api.host_play_command.assert_awaited_once()

    async def test_incomplete_readback_does_not_retry_replace(self):
        self.api.host_room_snapshot = AsyncMock(
            side_effect=[{"playlist": {"list": [101, 102]}}, {}]
        )
        with patch("asyncio.sleep", AsyncMock()), self.assertRaises(TogetherError):
            await self.e.host_set_song("303")
        self.api.host_sync_list.assert_awaited_once()
        self.api.host_play_command.assert_not_awaited()

    async def test_switch_does_not_rewrite_queue(self):
        self.e.snapshot = AsyncMock(return_value=snap())
        with patch("asyncio.sleep", AsyncMock()):
            await self.e.host_step(True)
            await self.e.host_step(False)
            await self.e.host_set_song("101")
        self.api.host_sync_list.assert_not_awaited()
        self.assertEqual(
            [
                c.kwargs["target_song_id"]
                for c in self.api.host_play_command.await_args_list
            ],
            ["102", "102", "101"],
        )

    async def test_conflict_retry_uses_latest_queue(self):
        self.e.snapshot = AsyncMock(
            side_effect=[
                snap(),
                dict(snap(), ids=["101", "404"]),
                dict(snap(), ids=["101", "404", "303"]),
                snap("303"),
            ]
        )
        with patch("asyncio.sleep", AsyncMock()):
            await self.e.host_set_song("303")
        self.assertEqual(
            self.api.host_sync_list.await_args.args[2], ["101", "404", "303"]
        )

    async def test_failed_host_exit_restarts_heartbeat(self):
        self.api.eapi = AsyncMock(side_effect=NcmError("temporary"))
        self.api._request = AsyncMock(return_value=(200, {"code": 503}, "", []))
        self.e.start_host_loop = Mock()
        answer = await self.command("退出")
        self.assertNotIn("已退出", answer)
        self.e.start_host_loop.assert_called_once()
        self.assertTrue(self.e.is_host)
        self.assertEqual(self.p._kv["room_id"], ROOM)
        self.assertEqual(self.p._owner, self.ev.unified_msg_origin)

    async def test_guest_exit_needs_confirmation(self):
        self.e._host = None
        self.e.current_room = AsyncMock(return_value={"inRoom": True, "roomId": ROOM})
        for result in [
            {"code": 503},
            {},
            {"code": 200, "data": False},
            {"code": 200, "data": {"result": False}},
        ]:
            self.api._request = AsyncMock(return_value=(200, result, "", []))
            self.assertNotIn("已退出", await self.command("退出"))
            self.assertEqual(self.p._room_id, ROOM)

    async def test_exit_timeout_confirmed_by_status(self):
        self.api.host_room_end = AsyncMock(side_effect=NcmError("timeout"))
        self.api._request = AsyncMock(
            return_value=(200, {"code": 200, "data": {"inRoom": False}}, "", [])
        )
        self.assertIn("已退出", await self.command("退出"))
        self.assertFalse(self.e.is_host)
        self.assertFalse(self.p._owner)
        self.assertFalse(self.p._kv["room_id"])

    async def test_ambiguous_recovery_keeps_binding(self):
        self.e._lost_room = self.e.host_state()
        self.e._host = None
        self.e._host_dead = True
        self.api.host_room_create = AsyncMock()
        self.e.host_attach = AsyncMock()
        for http, payload in [
            (200, {"code": 503, "data": {"inRoom": False}}),
            (503, {"code": 200, "data": {"inRoom": False}}),
            (
                200,
                {"code": 200, "data": {"inRoom": True, "roomInfo": {"roomId": ROOM}}},
            ),
            (
                200,
                {"code": 200, "data": {"inRoom": False, "roomInfo": {"roomId": ROOM}}},
            ),
            (200, {"code": 200, "data": {"inRoom": 2}}),
            (200, {"code": 200, "data": {"inRoom": True, "roomInfo": []}}),
        ]:
            self.api._request = AsyncMock(return_value=(http, payload, "", []))
            with self.assertRaises(NcmError):
                await self.p._recover()
            self.assertTrue(self.e.host_lost)
            self.assertEqual(self.p._room_id, ROOM)
            self.assertEqual(self.p._kv["host_room"]["roomId"], ROOM)
        self.api.host_room_create.assert_not_awaited()
        self.e.host_attach.assert_not_awaited()

    async def test_transient_account_errors_preserve_login(self):
        for http, result in [
            (503, {"code": 503}),
            (200, {"code": 503}),
            (200, {"code": 200}),
            (502, {"code": 301}),
        ]:
            self.api._request = AsyncMock(return_value=(http, result, "", []))
            with self.assertRaises(NcmError):
                await self.p._maintenance()
            self.assertFalse(getattr(self.p, "_invalid", False))
            self.assertFalse(self.p.context.sent)
            self.assertEqual(self.p._room_id, ROOM)

    async def test_explicit_expiry_is_reported(self):
        self.api._request = AsyncMock(return_value=(200, {"code": 301}, "", []))
        await self.p._maintenance()
        self.assertTrue(self.p._invalid)
        self.assertEqual(len(self.p.context.sent), 1)

    async def test_memory_failed_read_keeps_history_and_likes(self):
        for n in range(3):
            await self.c.observe(snap(str(101 + n)), HERE, 10 * n)
        orig = deepcopy(self.p._kv[self.c.key])
        self.assertEqual(orig["plays"], 3)
        with patch.object(self.p, "get_kv_data", side_effect=OSError("busy")):
            await self.c.liked(self.ev, "103")
            await self.c.observe(snap("104"), HERE, 30)
            self.assertIn("读取失败", await self.c.report(self.ev, "记忆"))
        self.assertEqual(self.p._kv[self.c.key], orig)
        self.assertIsNone(self.c.sample)
        await self.c.observe(snap("104"), HERE, 40)
        self.assertEqual(self.p._kv[self.c.key]["plays"], 4)
        self.assertEqual(self.p._kv[self.c.key]["seconds"], orig["seconds"])

    async def test_memory_failed_write_does_not_mutate_cached_book(self):
        await self.c.observe(snap(), HERE, 0)
        before = deepcopy(self.p._kv[self.c.key])
        with patch.object(self.p, "put_kv_data", side_effect=OSError("busy")):
            await self.c.observe(snap("102"), HERE, 10)
        self.assertEqual(self.p._kv[self.c.key], before)
        self.assertIsNone(self.c.sample)

    async def test_cross_midnight_counts_once_and_splits_time(self):
        today = date(2026, 1, 1)
        yesterday = today - timedelta(days=1)
        clock_patch = patch("ncm_companion.date", wraps=date)
        clock_patch.start().today.return_value = today
        self.addCleanup(clock_patch.stop)
        with patch("ncm_companion.date") as clock:
            clock.today.return_value = yesterday
            await self.c.observe(snap(), HERE, 0)
        with patch("ncm_companion.datetime") as wall:
            wall.now.return_value = datetime.combine(
                today, datetime.min.time()
            ) + timedelta(seconds=4)
            await self.c.observe(snap(pos=10), HERE, 10)
        daily = await self.c.report(self.ev, "日报")
        self.assertIn("歌101", daily)
        self.assertIn("4 秒", daily)
        self.assertIn("1 次", daily)
        for action in ["周报", "记忆"]:
            result = await self.c.report(self.ev, action)
            self.assertIn("10 秒", result)
            self.assertIn("1 次", result)
            self.assertEqual(result.count("歌101"), 1)
        self.assertEqual(
            self.p._kv[self.c.key]["days"][yesterday.isoformat()]["seconds"], 6
        )

    async def prepare_pick(self):
        self.e.snapshot = AsyncMock(return_value=snap())
        self.api.daily_recommend = AsyncMock(
            return_value=[{"id": "303", "name": "测试"}]
        )
        self.c.generate = AsyncMock(return_value="1")
        await self.c.observe(snap(), HERE, 10)

    async def test_paused_or_unverified_observation_blocks_selection(self):
        await self.prepare_pick()
        for sample, people in [
            (snap(status="PAUSE"), HERE),
            (snap(), {"unknown": True}),
        ]:
            await self.c.observe(sample, people, 22)
            self.assertNotIn("已排到", await self.command("选歌 放松"))
            await self.c.observe(snap(), HERE, 30)
        self.c.generate.assert_not_awaited()
        self.api.host_sync_list.assert_not_awaited()

    async def test_live_status_checked_before_model(self):
        await self.prepare_pick()
        self.e.presence.return_value = {"unknown": True}
        await self.c.choose(self.c.serial, False)
        self.c.generate.assert_not_awaited()
        self.api.host_sync_list.assert_not_awaited()

    async def test_room_changes_while_model_runs(self):
        await self.prepare_pick()
        for new_snap, new_people in [
            (snap(), {}),
            (snap(), {"partner": {"userId": "303"}}),
            (snap("102"), HERE),
            (snap(status="PAUSE"), HERE),
        ]:
            self.e.snapshot.side_effect = [snap(), new_snap]
            self.e.presence.side_effect = [HERE, new_people]
            result = await self.c.choose(self.c.serial, False)
            self.assertNotIn("已排到", result)
        self.api.host_sync_list.assert_not_awaited()

    async def test_deferred_commit_rechecks_presence(self):
        await self.prepare_pick()
        self.e.presence.side_effect = [HERE, HERE, {"unknown": True}]
        result = await self.command("选歌")
        self.assertIn("取消", result)
        self.api.host_sync_list.assert_not_awaited()

    async def test_diagnostic_only_reports_chat_availability(self):
        self.api.account = AsyncMock(return_value={"userId": "100", "loggedIn": True})
        self.api.eapi = AsyncMock(return_value={"code": 200})
        self.e.current_room = AsyncMock(
            return_value={
                "inRoom": True,
                "roomId": ROOM,
                "creatorId": "100",
                "roomInfo": {"chatRoomId": "987654321"},
            }
        )
        result = await self.command("诊断")
        self.assertIn("检测到聊天室编号", result)
        self.assertNotIn("987654321", result)
        self.assertIn("未接入消息收发", result)
        self.assertFalse(self.p.context.sent)
        self.e.current_room.side_effect = NcmError("offline")
        result = await self.command("诊断")
        self.assertNotIn("当前没有在房间里", result)
        self.assertIn("读取失败", result)

    async def test_good_credentials_and_room_recover_after_transient_error(self):
        self.e._lost_room = self.e.host_state()
        self.e._host = None
        self.e._host_dead = True
        self.e._uid = None
        self.api._request = AsyncMock(
            side_effect=[
                (503, {"code": 503}, "", []),
                (200, {"code": 200, "profile": {"userId": 100}}, "", []),
                (
                    200,
                    {
                        "code": 200,
                        "data": {
                            "inRoom": True,
                            "roomInfo": {"creatorId": 100, "roomId": ROOM},
                        },
                    },
                    "",
                    [],
                ),
            ]
        )
        self.api.host_room_snapshot = AsyncMock(
            return_value={"playlist": {"displayList": []}}
        )
        self.e.start_host_loop = Mock()
        with self.assertRaises(NcmError):
            await self.p._maintenance()
        await self.p._maintenance()
        self.assertTrue(self.e.is_host)
        self.e.start_host_loop.assert_called_once()
        self.assertEqual(self.p._room_id, ROOM)
        self.assertFalse(self.p.context.sent)

    async def test_confirmed_exit_keeps_memory(self):
        await self.c.observe(snap(), HERE, 10)
        self.api.eapi = AsyncMock(return_value={"code": 200})
        self.assertIn("已退出", await self.command("退出"))
        self.assertIn("歌101", await self.command("记忆"))
        self.assertFalse(self.e.is_host)

    async def test_stale_room_never_written_after_lookup(self):
        self.api.host_room_snapshot = AsyncMock(
            return_value={
                "roomInfo": {"roomId": "OTHER"},
                "playlist": {"displayList": []},
            }
        )
        with self.assertRaises(TogetherError):
            await self.e.host_set_song("202")
        self.api.host_sync_list.assert_not_awaited()
