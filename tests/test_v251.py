"""心跳、故障恢复和并发回归。拦截所有外网请求。"""

import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from astrbot.api.event import AstrMessageEvent
from astrbot.api.star import Context

import main
import ncm_client as nc

END = {"inRoom": False, "roomInfo": {}}
ROOM = "room-one"
SAME = {"inRoom": True, "roomInfo": {"roomId": ROOM, "creatorId": 100}}
OTHER = {"inRoom": True, "roomInfo": {"roomId": "room-two", "creatorId": 100}}
REJECT = {"code": 488}
OK = {"code": 200, "data": {"result": True}}


class TestHeartbeat(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        guard = patch(
            "aiohttp.ClientSession._request", side_effect=AssertionError("禁止联网")
        )
        http = guard.start()
        self.addCleanup(guard.stop)
        self.addCleanup(http.assert_not_called)
        tmp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[2])
        self.addCleanup(tmp.cleanup)
        self.cfg = {"data_dir": tmp.name, "companion_enabled": False}
        self.p = main.NeteaseTogetherPlugin(Context(), self.cfg)
        self.addAsyncCleanup(self.p.terminate)
        self.e = self.p.engine
        self.client = self.p.client
        self.client.set_cookie("MUSIC_U=stub")
        self.e._uid = "100"
        self.p._auth_check = time.monotonic() + 300
        self.e._host = {"roomId": ROOM, "creatorId": "100", "createdAt": time.time()}
        self.owner = "test:FriendMessage:1"
        await self.p._bind(AstrMessageEvent(umo=self.owner), ROOM)
        self.e.snapshot = AsyncMock(
            return_value={
                "roomId": ROOM,
                "songId": "99",
                "playStatus": "PAUSE",
                "elapsed": 3.125,
                "ids": ["99"],
            }
        )
        self.client.eapi = AsyncMock(return_value=REJECT)
        self.client.together_status = AsyncMock(return_value=END)
        self.client.host_room_create = AsyncMock(
            return_value={"room_id": "new-room", "creator_id": "100"}
        )
        self.e.start_host_loop = Mock()

    async def beats(self, n):
        sleep = AsyncMock(side_effect=[None] * (n - 1) + [asyncio.CancelledError()])
        with patch("asyncio.sleep", sleep):
            await self.e._host_loop(3)
        return [call.args[0] for call in sleep.await_args_list]

    async def test_488_triggers_immediate_recheck_and_only_one_invitation(self):
        await self.beats(1)
        self.client.eapi.assert_awaited_once()
        self.assertTrue(self.e.host_lost)
        self.assertTrue(self.p._recovery_event.is_set())
        self.assertIn("488", self.e.heartbeat_status())
        self.client.host_room_create.assert_not_awaited()
        await self.p._persist_host()
        self.assertEqual(self.p._kv["host_room"]["roomId"], ROOM)
        await self.p._maintenance()
        await self.p._recover()
        self.assertEqual(self.client.together_status.await_count, 2)
        self.assertEqual(self.p._room_id, "new-room")
        self.assertEqual(self.p._kv["host_room"]["roomId"], "new-room")
        self.client.host_room_create.assert_awaited_once()
        self.e.start_host_loop.assert_called_once()
        self.assertEqual([m[0] for m in self.p.context.sent], [self.owner])

    async def test_488_then_same_room_does_not_reset_host(self):
        host = self.e._host
        self.client.together_status.return_value = SAME
        self.client.eapi.side_effect = [{"code": "488"}] * 7 + [OK]
        waits = await self.beats(8)
        self.assertEqual(self.client.together_status.await_count, 7)
        self.assertIs(self.e._host, host)
        self.assertEqual(self.e._beat_failures, 0)
        self.assertGreater(self.e._last_beat, 0)
        self.assertLessEqual(max(waits), 12)
        self.assertLessEqual(waits[-1], 3)
        self.assertFalse(self.p._recovery_event.is_set())
        self.client.host_room_create.assert_not_awaited()

    async def test_unknown_status_after_five_failures_keeps_retrying(self):
        self.client.together_status.side_effect = nc.NcmError("offline")
        await self.beats(8)
        self.assertEqual(self.client.eapi.await_count, 8)
        self.assertTrue(self.e.is_host)
        self.assertFalse(self.e.host_lost)
        self.assertIn("状态待确认", self.e._beat_reason)
        self.assertEqual(self.p._room_id, ROOM)

    async def test_room_reappears_before_recovery(self):
        self.client.together_status.side_effect = [END, SAME]
        old_time = self.e.host_state()["createdAt"]
        await self.beats(1)
        await self.p._maintenance()
        self.assertEqual(self.e.host_room_id, ROOM)
        self.assertEqual(self.e.host_state()["createdAt"], old_time)
        self.e.start_host_loop.assert_called_once()
        self.client.host_room_create.assert_not_awaited()
        self.assertFalse(self.p.context.sent)

    async def test_moved_to_another_room_never_takes_it_over(self):
        self.client.together_status.return_value = OTHER
        await self.beats(1)
        await self.p._maintenance()
        self.assertFalse(self.p._owner)
        self.assertFalse(self.e.is_host)
        self.client.host_room_create.assert_not_awaited()
        self.e.start_host_loop.assert_not_called()

    async def test_moved_then_empty_does_not_recreate(self):
        self.client.together_status.side_effect = [OTHER, END]
        await self.beats(1)
        await self.p._maintenance()
        self.client.host_room_create.assert_not_awaited()
        self.assertFalse(self.p._room_id)

    async def test_switched_host_without_room_id_change(self):
        self.client.together_status.return_value = {
            "inRoom": True,
            "roomInfo": {"roomId": ROOM, "creatorId": 300},
        }
        await self.beats(1)
        await self.p._maintenance()
        self.assertFalse(self.p._owner)
        self.client.host_room_create.assert_not_awaited()

    async def test_confirmation_unavailable_preserves_binding_until_retry(self):
        self.client.together_status.side_effect = [END, nc.NcmError("offline"), END]
        await self.beats(1)
        with self.assertRaises(nc.NcmError):
            await self.p._maintenance()
        self.assertTrue(self.e.host_lost)
        self.assertEqual(self.p._room_id, ROOM)
        self.client.host_room_create.assert_not_awaited()
        await self.p._maintenance()
        self.client.host_room_create.assert_awaited_once()

    async def test_auto_recreate_disabled(self):
        self.cfg["auto_recreate_room"] = False
        await self.beats(1)
        await self.p._maintenance()
        self.assertFalse(self.p._owner)
        self.assertFalse(self.p.context.sent)
        self.client.host_room_create.assert_not_awaited()

    async def test_recreate_is_rate_limited_and_rechecks(self):
        await self.beats(1)
        await self.p._maintenance()
        await self.beats(1)
        await self.p._maintenance()
        self.assertTrue(self.e.host_lost)
        self.client.host_room_create.assert_awaited_once()
        self.p._recreate_after = 0
        self.client.together_status.return_value = OTHER
        await self.p._maintenance()
        self.client.host_room_create.assert_awaited_once()
        self.assertFalse(self.p._owner)

    async def test_stale_response_after_room_change_is_ignored(self):
        async def change():
            self.e._host = {"roomId": "new-room", "creatorId": "100"}
            return END

        self.client.together_status.side_effect = change
        await self.beats(1)
        self.assertEqual(self.e.host_room_id, "new-room")
        self.assertFalse(self.p._recovery_event.is_set())

    async def test_cancel_while_probing_does_not_trigger_recovery(self):
        waiting = asyncio.Event()

        async def probe():
            waiting.set()
            await asyncio.Event().wait()

        self.client.together_status.side_effect = probe
        self.e._host_task = asyncio.create_task(self.e._host_loop(3))
        await asyncio.wait_for(waiting.wait(), 3)
        await asyncio.wait_for(self.e.stop_host_loop(), 3)
        self.assertFalse(self.p._recovery_event.is_set())
        self.assertFalse(self.e.host_lost)

    async def test_watch_wakes_during_long_backoff(self):
        waiting = asyncio.Event()
        recovered = asyncio.Event()
        self.p.tick_seconds = Mock(return_value=180)
        maintenance = self.p._maintenance

        async def watch():
            if not waiting.is_set():
                waiting.set()
                raise nc.NcmError("temporary")
            await maintenance()
            recovered.set()

        self.p._maintenance = watch
        self.p._watch_task = asyncio.create_task(self.p._watch_loop())
        await asyncio.wait_for(waiting.wait(), 3)
        await asyncio.wait_for(self.e._host_loop(3), 3)
        await asyncio.wait_for(recovered.wait(), 3)
        self.client.host_room_create.assert_awaited_once()

    async def test_slow_snapshot_still_sends_heartbeat_once(self):
        self.e.heartbeat_interval = 0.1
        self.client.eapi.return_value = OK

        async def stalled(*args):
            await asyncio.Event().wait()

        self.e.snapshot.side_effect = stalled
        await asyncio.wait_for(self.e.host_beat(), timeout=1.5)
        self.e.snapshot.assert_awaited_once()
        self.client.eapi.assert_awaited_once()

    async def test_heartbeat_echo_and_rejection_codes(self):
        for response in [REJECT, {"code": 200, "data": {"code": "488"}}]:
            self.client.eapi.return_value = response
            with self.assertRaises(nc.NcmBusinessError) as raised:
                await self.e.host_beat()
            self.assertEqual(raised.exception.code, "488")
        endpoint, payload = self.client.eapi.await_args.args
        self.assertEqual(endpoint, "listen/together/heartbeat")
        self.assertEqual(
            (
                payload["roomId"],
                payload["songId"],
                payload["playStatus"],
                payload["progress"],
            ),
            (ROOM, 99, "PAUSE", 3125),
        )

    async def test_negative_ack_never_counts_as_success(self):
        for part in [False, {"success": False}, {"result": False}]:
            self.client.eapi.return_value = {"code": 200, "data": part}
            with self.assertRaises(nc.NcmError):
                await self.e.host_beat()
        self.client.eapi.return_value = {"code": 200, "result": False}
        with self.assertRaises(nc.NcmError):
            await self.e.host_beat()

    async def test_inconsistent_status_is_never_treated_as_ended(self):
        self.client.together_status = nc.NcmClient.together_status.__get__(self.client)
        for payload in [
            {"inRoom": False, "roomId": "other"},
            {"inRoom": True, "roomId": "other", "roomInfo": {"roomId": ROOM}},
        ]:
            self.client._api_post = AsyncMock(
                return_value={"code": 200, "data": payload}
            )
            await self.beats(1)
            self.assertTrue(self.e.is_host)
            self.assertFalse(self.p._recovery_event.is_set())

    async def test_uncertain_heartbeat_blocks_idle_rotation(self):
        self.e._host["createdAt"] = time.time() - 7200
        self.client.together_status.side_effect = nc.NcmError("offline")
        self.e.presence = AsyncMock(return_value={"users": [{"userId": "100"}]})
        await self.beats(1)
        self.assertEqual(await self.e.idle_action(), "")
        self.e.presence.assert_not_awaited()

    async def test_delayed_recovery_cannot_overwrite_new_binding(self):
        await self.beats(1)
        self.p._room_id = "new-binding"
        await self.p._recover()
        self.client.host_room_create.assert_not_awaited()
        self.assertEqual(self.p._room_id, "new-binding")

    async def test_auto_advance_failure_is_not_a_heartbeat_failure(self):
        self.client.eapi.return_value = OK
        self.e.auto_advance = True
        self.e.host_maybe_advance = AsyncMock(side_effect=nc.NcmError("advance failed"))
        await self.beats(1)
        self.e.host_maybe_advance.assert_awaited_once()
        self.assertEqual(self.e._beat_failures, 0)
        self.client.together_status.assert_not_awaited()

    async def test_ordinary_timeout_rechecks_on_third_attempt(self):
        self.client.eapi.side_effect = nc.NcmError("timeout")
        await self.beats(3)
        self.client.together_status.assert_awaited_once()
        self.assertTrue(self.e.host_lost)
