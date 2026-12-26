"""建房只发文字链接，独立验证 QQ 指令、AI 工具和旧配置。"""

import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from astrbot.api.event import AstrMessageEvent
from astrbot.api.message_components import Plain
from astrbot.api.star import Context

import main
import ncm_invite
from ncm_client import NcmError


class PlainInviteTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        block = patch("aiohttp.ClientSession._request", side_effect=AssertionError("禁止联网"))
        self.addCleanup(block.stop)
        self.addCleanup(block.start().assert_not_called)
        self.p = main.NeteaseTogetherPlugin(Context(), {
            "data_dir": d.name, "companion_enabled": False, "card_mode": "both",
        })
        self.addAsyncCleanup(self.p.terminate)
        self.e = self.p.engine
        self.e._uid = "100"
        self.e.start_host_loop = Mock()
        self.e.snapshot = AsyncMock(return_value={"ids": [], "queueComplete": True})
        self.p.client.set_cookie("MUSIC_U=stub")
        self.p.client.together_status = AsyncMock(return_value={
            "inRoom": True, "roomInfo": {"roomId":"demo_room", "creatorId":"100"}})
        self.p.client.host_room_create = AsyncMock(
            return_value={"room_id": "demo_room", "creator_id": "100"})
        self.ev = AstrMessageEvent(umo="ces:FriendMessage:42")
        self.ev.send = AsyncMock(return_value=None)
        self.p._send_card = AsyncMock(return_value=True)
        self.p._fetch_bytes = AsyncMock(side_effect=AssertionError("禁止下载封面"))

    async def command(self, command):
        self.ev.message_str = "/一起听 " + command
        results = [r async for r in self.p.cmd_together(self.ev)]
        self.assertTrue(all(r.kind == "plain" for r in results))
        return [r.payload for r in results]

    def single_text(self):
        self.ev.send.assert_awaited_once()
        chain = self.ev.send.await_args.args[0].chain
        self.assertEqual(len(chain), 1)
        self.assertIsInstance(chain[0], Plain)
        self.p._send_card.assert_not_called()
        return chain[0].text

    async def test_command_and_repeated_creation_ignore_old_card_modes(self):
        for mode in ("both", "image", "json"):
            self.p.cfg["card_mode"] = mode
            reply, = await self.command("建房")
            self.assertEqual(reply.count("https://"), 1)
            self.assertNotRegex(reply, "扫码|卡片|二维码")
            link = reply.splitlines()[-1]
            self.assertEqual(link, self.e.host_links()["official"])
            self.assertEqual(await ncm_invite.resolve_invite(link), ("demo_room", "100"))
            self.assertEqual(await self.command("链接"), [link])
        self.p.client.host_room_create.assert_awaited_once()
        self.e.snapshot.assert_awaited_once()
        self.p._send_card.assert_not_called()
        self.p._fetch_bytes.assert_not_called()
        self.ev.send.assert_not_called()
        self.assertFalse(self.p.context.sent)

    async def test_tool_creates_and_directly_sends_link(self):
        feedback = await self.p.tool_together_create(self.ev)
        self.assertEqual(self.single_text(), self.e.host_links()["official"])
        self.assertNotIn("https://", feedback)
        self.assertNotIn("卡片", feedback)

    async def test_tool_uses_latest_song(self):
        async def set_song(song_id, duration):
            self.e._host["songId"] = song_id
        self.e.host_set_song = AsyncMock(side_effect=set_song)
        self.p._song_from_query = AsyncMock(return_value=({"id":"101", "name":"demo"}, None))
        await self.p.tool_together_create(self.ev, song="demo")
        self.assertIn("songId=101&roomId=demo_room&inviterId=100", self.single_text())

    async def test_tool_send_failure_gives_unmodified_url(self):
        self.ev.send.side_effect = OSError("send failed")
        feedback = await self.p.tool_together_create(self.ev)
        self.assertIn("未获确认", feedback)
        self.assertEqual(feedback.splitlines()[-1], self.e.host_links()["official"])
        self.assertEqual(self.single_text(), self.e.host_links()["official"])

    async def test_no_link_after_rebind_while_searching(self):
        async def rebind(_):
            self.p._owner = "other:FriendMessage:24"
            return {"id": "101", "name": "demo"}, None
        self.p._song_from_query = rebind
        self.e.host_set_song = AsyncMock()
        feedback = await self.p.tool_together_create(self.ev, song="demo")
        self.assertNotIn("https://", feedback)
        self.ev.send.assert_not_called()
        self.e.host_set_song.assert_not_called()

    async def test_denied_cannot_obtain_link(self):
        self.ev.role = "member"
        self.assertNotIn("https://", (await self.command("建房"))[0])
        self.assertNotIn("https://", await self.p.tool_together_create(self.ev))
        self.p.client.host_room_create.assert_not_called()
        self.ev.send.assert_not_called()

    async def test_manual_card_still_available(self):
        await self.command("建房")
        self.p._send_card.assert_not_called()
        await self.command("卡片")
        self.p._send_card.assert_awaited_once()
        self.assertEqual(self.p._send_card.await_args.args[1], self.e.host_links()["official"])

    async def test_desktop_fallback_link(self):
        self.p.cfg["client_path"] = "fake"
        self.p.client.host_room_create.side_effect = NcmError("offline")
        self.p.cdp = SimpleNamespace(supported=True, create_room=AsyncMock(return_value={
            "roomId":"cdp_demo", "roomInfo":{"roomId":"cdp_demo","creatorId":100}}))
        link = (await self.command("建房"))[-1].splitlines()[-1]
        self.assertEqual(await ncm_invite.resolve_invite(link), ("cdp_demo", "100"))
        self.p._send_card.assert_not_called()

    async def test_phone_invitation(self):
        await self.command("建房")
        self.assertEqual((await self.command("链接"))[0],
                         "https://st.music.163.com/listen-together/share/index.html?songId=&roomId=demo_room&inviterId=100")
        for value in ("0", "-1", "", "invalid"):
            self.e._host["songId"] = value
            self.assertIn("songId=&", self.e.host_links()["official"])
        self.e._host["songId"] = "101"
        self.assertIn("songId=101&", self.e.host_links()["official"])

    async def test_no_stale_share(self):
        await self.command("建房")
        self.p.client.together_status.return_value = {"inRoom": False, "roomInfo": {}}
        self.p.client.together_invite = AsyncMock()
        for cmd in ("链接", "建房", "卡片", "邀请 333", "进房检测"):
            msg, = await self.command(cmd)
            self.assertNotIn("https://", msg)
            self.assertIn("已离房", msg)
        self.assertNotIn("https://", await self.p.tool_together_create(self.ev))
        self.p.client.together_invite.assert_not_called()
        self.p._send_card.assert_not_called()
        self.ev.send.assert_not_called()
        self.p.client.host_room_create.assert_awaited_once()

    async def test_conflicting_status_preserves_owner(self):
        await self.command("建房")
        for room in ({"roomId":"different", "creatorId":"100"},
                     {"roomId":"demo_room", "creatorId":"999"}, {"roomId":"demo_room"}):
            self.p.client.together_status.return_value = {"inRoom": True, "roomInfo": room}
            self.assertNotIn("https://", (await self.command("链接"))[0])
        self.p.client.together_status.side_effect = NcmError("offline")
        self.assertIn("保留绑定", (await self.command("建房"))[0])
        self.assertEqual(self.p._owner, self.ev.unified_msg_origin)
        self.assertTrue(self.e.is_host)

    async def test_native_invitation_negative_receipt(self):
        await self.command("建房")
        self.p.client.together_invite = AsyncMock(return_value={"success": False})
        results = [r.payload async for r in self.p._gen_tool_invite(self.ev, "200")]
        self.assertIn("未确认", results[0])

    async def test_listener_changes(self):
        await self.command("建房")
        self.e.logger = Mock()
        for people in (["100"], ["100","guest_one"], ["100","guest_two"], ["100"]):
            self.e._record_listeners({"roomId":"demo_room","users":[{"userId":i} for i in people]})
        self.assertIn("离开", self.e.listener_summary())
        events = [c.args[0] % c.args[1:] for c in self.e.logger.method_calls]
        for word in ["离开", "加入", "更换"]:
            self.assertIn(word, str(events))
        self.assertNotIn("guest_", str(events))
        self.assertNotIn("demo_room", str(events))
        self.assertNotIn("_lastListener", self.e.host_state())

    async def test_observation_missing_users(self):
        await self.command("建房")
        check = self.p._member_state
        host = self.e._host
        for payload in (None, {}, {"code":488}, {"data":{"roomInfo":{"roomId":"demo_room"}}}):
            self.assertEqual(check(payload,host), "状态未知")
        no_users = {"roomInfo":{"roomId":"demo_room","creatorId":"100"}}
        self.assertEqual(check(no_users, host), "未读到成员列表")
        no_users["roomInfo"]["roomUsers"] = [{"userId":"100"}]
        self.assertEqual(check(no_users, host), "只有房主")
        self.assertEqual(check({"inRoom":False}, host), "接口报告房主离房")

    async def test_probe_after_rejection(self):
        import asyncio
        await self.command("建房")
        host = self.e._host
        calls = []

        async def check(path, payload):
            self.assertEqual(path, "listen/together/status/get")
            calls.append(path)
            if len(calls) == 2:
                host["_ackCount"] = 3
                ids = ["100", "guest_name"]
            elif len(calls) == 3:
                host["_rejectCount"] = 1
                self.e._host = None
                return {"inRoom":False}
            else:
                ids = ["100"]
            return {"code":200, "data":{"roomInfo":{"roomId":"demo_room","creatorId":"100",
                    "roomUsers":[{"userId":u} for u in ids]}}}

        self.p.client.eapi = AsyncMock(side_effect=check)
        watch = self.p._observe_join
        self.p._observe_join = lambda e,h,d: watch(e,h,d, duration=1, interval=0.01)
        self.assertIn("https://", (await self.command("进房检测"))[0])
        self.assertIn("正在进行", (await self.command("进房检测"))[0])
        await asyncio.wait_for(self.p._probe_task, 2)
        result = (await self.command("检测结果"))[0]
        for word in ["已结束", "只有房主", "检测到听友", "488 拒绝 1 次", "心跳确认 3 次", "原房保活"]:
            self.assertIn(word, result)
        for word in ("guest_name", "demo_room", "https://"):
            self.assertNotIn(word, result)
        self.assertEqual(len(calls), 3)
        self.assertFalse(self.p.context.sent)
        self.ev.unified_msg_origin = "ces:FriendMessage:other"
        self.assertNotIn("488", (await self.command("检测结果"))[0])

    async def test_probe_permissions_and_cleanup(self):
        await self.command("建房")
        self.p.client.eapi = AsyncMock(return_value={})
        self.ev.role = "member"
        self.assertIn("管理员私聊", (await self.command("进房检测"))[0])
        self.p.client.eapi.assert_not_awaited()
        self.ev.role = "admin"
        await self.command("进房检测")
        task = self.p._probe_task
        await self.p.terminate()
        self.assertTrue(task.done())
        self.assertIsNone(self.p._probe_data)
