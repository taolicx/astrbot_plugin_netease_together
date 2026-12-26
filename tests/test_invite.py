"""手机分享、进房真值和心跳观测回归，全部离线。"""
import asyncio
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import aiohttp
from astrbot.api.event import AstrMessageEvent
from astrbot.api.star import Context

import main
import ncm_client
import ncm_invite as inv

SHORT = "https://163cn.tv/QA_code"
TEXT = "我的耳机分你一半，和我一起听歌吧～快点开看看 " + SHORT + " (@网易云音乐)"
LONG = "https://st.music.163.com/listen-together/share/index.html?songId=9&roomId=room_123&inviterId=200"
AWAY = {"inRoom": False, "roomInfo": {}}
INSIDE = {"inRoom": True, "roomInfo": {"roomId": "room_123", "creatorId": "200", "chatRoomId": "chat-qa"}}
OTHER = {"inRoom": True, "roomInfo": {"roomId": "different"}}


class InviteCases(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        http = patch("aiohttp.ClientSession._request", side_effect=AssertionError("禁止联网"))
        self.addCleanup(http.stop)
        self.addCleanup(http.start().assert_not_called)
        self.p = main.NeteaseTogetherPlugin(Context(), {"data_dir": tmp.name, "companion_enabled": False})
        self.addAsyncCleanup(self.p.terminate)
        self.e = self.p.engine
        self.e._uid = "100"
        self.c = self.p.client
        self.c.set_cookie("MUSIC_U=stub")
        self.c.together_status = AsyncMock(side_effect=[AWAY, INSIDE])
        self.c.together_accept = AsyncMock(return_value={"code": 200, "data": {}})
        self.e.snapshot = AsyncMock(return_value={"songId": "9", "ids": ["9"]})
        self.ev = AstrMessageEvent(TEXT, umo="qq:FriendMessage:42")
        self.redir = AsyncMock(return_value=LONG)
        guard = patch.object(inv, "_redirect", self.redir)
        guard.start()
        self.addCleanup(guard.stop)
        self.guard = guard

    async def auto(self, text=TEXT):
        self.ev.message_str = text
        return [r.payload async for r in self.p.cmd_link(self.ev)]

    async def test_mobile_text_hits_before_model(self):
        self.assertRegex(TEXT, inv.LINK_PATTERN)
        self.p._llm_enabled = lambda: False
        answers = await self.auto()
        self.assertEqual(len(answers), 1)
        self.assertIn("网易云已确认", answers[0])
        self.assertTrue(self.ev.stopped)
        self.redir.assert_awaited_once_with("QA_code")
        self.c.together_accept.assert_awaited_once_with("room_123", "200")
        self.assertEqual(self.p._room_id, "room_123")
        self.assertEqual(self.e._joined_chat, ("room_123", "chat-qa"))
        self.assertEqual(self.p._owner, self.ev.unified_msg_origin)

    async def test_command_wrapped_share(self):
        self.assertIn("网易云已确认", (await self.auto("/一起听 加入 " + TEXT))[0])
        self.c.together_accept.assert_awaited_once()

    async def test_command_short_link(self):
        answers = [r.payload async for r in self.p._dispatch_together(self.ev, "加入 " + SHORT)]
        self.assertIn("网易云已确认", answers[0])

    async def test_tool_accepts_short_link(self):
        answers = [r.payload async for r in self.p._gen_tool_together_join(self.ev, link=SHORT)]
        self.assertIn("网易云已确认", answers[0])

    async def test_numeric_join(self):
        answers = [r.payload async for r in self.p._tg_join(self.ev, "room_123 200")]
        self.assertIn("网易云已确认", answers[0])
        self.redir.assert_not_called()

    async def test_long_and_multi(self):
        self.assertEqual(await inv.resolve_invite(LONG.replace("share/", "multishare/").replace("inviterId", "inviterUid")), ("room_123", "200"))
        self.assertIn("网易云已确认", (await self.auto("来听歌 " + LONG))[0])
        self.redir.assert_not_called()

    async def test_bare_short(self):
        self.assertIn("网易云已确认", (await self.auto(SHORT))[0])

    async def test_song_share_unaffected(self):
        self.redir.return_value = "https://music.163.com/song?id=9"
        self.assertEqual(await self.auto("分享一首歌 " + SHORT), [])
        self.redir.assert_not_called()
        self.assertEqual(await self.auto(SHORT), [])
        self.assertFalse(self.ev.is_stopped())
        self.c.together_accept.assert_not_called()

    async def test_invalid_do_not_send_requests(self):
        for bad in [LONG.replace("163.com", "163.com.evil.example"), LONG.replace("https:", "http:"),
                    LONG.replace("163.com", "163.com:8090"), LONG.replace("st.", "user@st."),
                    LONG + "&roomId=abcde", LONG + "&inviterUid=201", SHORT + " " + LONG,
                    "https://163cn.tv.evil.example/Q", "https://163cn.tv/../../Q", SHORT + "?roomId=abcde",
                    LONG.replace("room_123", "x"), LONG.replace("200", "abc")]:
            with self.subTest(bad=bad), self.assertRaises(inv.InviteError):
                await inv.resolve_invite(bad)
        self.redir.assert_not_called()

    async def test_redirect_read_once_without_follow(self):
        self.guard.stop()
        session = MagicMock()
        session.__aenter__.return_value = session
        response = session.get.return_value.__aenter__.return_value
        response.status = 302
        response.headers = {"Location": LONG}
        with patch.object(aiohttp, "ClientSession", return_value=session) as construct:
            self.assertEqual(await inv.resolve_invite(TEXT), ("room_123", "200"))
            kwargs = construct.call_args.kwargs
            self.assertFalse(kwargs["trust_env"])
            self.assertIsInstance(kwargs["cookie_jar"], aiohttp.DummyCookieJar)
            self.assertLessEqual(kwargs["timeout"].total, 5)
            self.assertIs(session.get.call_args.kwargs["allow_redirects"], False)
            self.assertEqual(session.get.call_args.args, (SHORT,))
            self.assertNotIn("Cookie", session.get.call_args.kwargs["headers"])
            session.get.assert_called_once()
            response.headers = {"Location": "https://other.example/"}
            with self.assertRaises(inv.InviteError):
                await inv.resolve_invite(SHORT)
            self.assertEqual(session.get.call_count, 2)
            session.get.side_effect = asyncio.TimeoutError()
            self.assertIn("短链暂时无法展开", (await self.auto())[0])
            self.assertTrue(self.ev.is_stopped())
            self.c.together_accept.assert_not_called()

    async def test_bad_share_stops_fallback(self):
        self.redir.return_value = "https://music.163.com/song?id=9"
        self.assertIn("未能识别", (await self.auto())[0])
        self.assertTrue(self.ev.stopped)
        self.c.together_accept.assert_not_called()

    async def test_permissions_before_resolution(self):
        self.ev.role = "member"
        self.assertIn("管理员", (await self.auto())[0])
        self.ev.role = "admin"
        self.p._owner = "qq:FriendMessage:303"
        self.assertIn("其他会话", (await self.auto())[0])
        self.redir.assert_not_called()
        self.c.together_accept.assert_not_called()

    async def test_not_logged_in(self):
        self.c.set_cookie("")
        self.assertIn("未登录", (await self.auto())[0])
        self.redir.assert_not_called()

    async def test_own_invitation(self):
        self.e._uid = "200"
        self.assertIn("自己的邀请", (await self.auto())[0])
        self.c.together_accept.assert_not_called()

    async def test_no_takeover_of_host_or_guest(self):
        self.e._host = {"roomId": "local-room"}
        self.assertIn("退出", (await self.auto())[0])
        self.e._host = None
        self.c.together_status.side_effect = [OTHER]
        self.assertIn("其他房间", (await self.auto())[0])
        self.c.together_accept.assert_not_called()

    async def test_accept_without_membership_cannot_claim_join(self):
        self.c.together_status.side_effect = [AWAY] * 4
        with patch("asyncio.sleep", AsyncMock()):
            self.assertIn("未确认", (await self.auto())[0])
        self.c.together_accept.assert_awaited_once()
        self.e.snapshot.assert_not_called()
        self.assertFalse(self.p._owner)
        self.assertEqual(self.e._joined_chat, ("", ""))

    async def test_delayed_status(self):
        self.c.together_status.side_effect = [AWAY, AWAY, INSIDE]
        with patch("asyncio.sleep", AsyncMock()):
            self.assertIn("网易云已确认", (await self.auto())[0])
        self.c.together_accept.assert_awaited_once()

    async def test_conflicting_status(self):
        self.c.together_status.side_effect = [AWAY, OTHER]
        self.assertIn("未确认", (await self.auto())[0])
        self.assertFalse(self.p._owner)

    async def test_conflicting_reply(self):
        self.c.together_accept.return_value = {"data": {"roomInfo": {"roomId": "other"}}}
        self.assertIn("不一致", (await self.auto())[0])
        self.assertFalse(self.p._owner)

    async def test_repeat_concurrent(self):
        self.c.together_status.side_effect = [AWAY, INSIDE, INSIDE]
        results = await asyncio.gather(self.auto(), self.auto())
        self.assertEqual(sum("网易云已确认" in x[0] for x in results), 2)
        self.c.together_accept.assert_awaited_once()

    async def test_no_playlist_needed(self):
        self.e.snapshot.side_effect = ncm_client.NcmError("empty")
        self.assertIn("网易云已确认", (await self.auto())[0])
        self.assertTrue(self.p._owner)

    async def test_official_negative_result(self):
        self.c._api_post = AsyncMock(return_value={"code":200,"data":{"result":False}})
        with self.assertRaises(ncm_client.NcmError):
            await ncm_client.NcmClient.together_accept(self.c, "room_123", "200")

    async def test_diagnostics_without_ids(self):
        self.e._host = {"roomId":"sensitive-room", "creatorId":"100", "createdAt":time.time()}
        self.e.logger = Mock()
        self.c.eapi = AsyncMock(side_effect=[
            {"code":200, "data":{"roomInfo":{"roomId":"sensitive-room", "roomUsers":[{"userId":"secret-id"}]}}},
            {"code":200}, {"code":488}])
        await self.e.presence()
        with patch("asyncio.sleep", AsyncMock()):
            await asyncio.wait_for(self.e._host_loop(3), 2)
        messages = [c.args[0] % c.args[1:] for c in self.e.logger.method_calls]
        self.assertIn("首次心跳已确认", str(messages))
        self.assertIn("确认次数=1", str(messages))
        self.assertIn("曾检测到听友=True", str(messages))
        self.assertIn("488", str(messages))
        self.assertNotIn("secret-id", str(messages))
        self.assertNotIn("sensitive-room", str(messages))
