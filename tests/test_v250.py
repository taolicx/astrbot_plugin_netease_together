"""不需要账号。覆盖真实进程间通信、协议、陪聊和播放授权。"""

import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "tests" / "_stub"), str(ROOT)]
from astrbot.api.event import AstrMessageEvent
from astrbot.api.star import Context
import main
import ncm_im as im
from ncm_client import NcmClient, NcmError
from ncm_room_chat import intent

PROFILE = {"userId": "100", "loggedIn": True, "nickname": "机器人", "avatar": "test"}
LOGIN = {"accId": "fake-self", "token": "mock-token"}
HERE = {
    "roomId": "R001",
    "chatRoomId": "123456",
    "partner": {"userId": "202"},
    "users": [{"userId": "100"}, {"userId": "202"}],
}
SONG = {
    "songId": "101",
    "song": {"name": "春天", "id": "101", "artists": ["甲"]},
    "roomId": "R001",
    "playStatus": "PLAY",
    "elapsed": 8,
    "duration": 180,
    "ids": ["101", "102"],
    "index": 0,
    "queueComplete": True,
}


def incoming(text="在听吗", **fields):
    return dict(
        {
            "msg_type_": 0,
            "from_id_": "202",
            "msg_attach_": text,
            "client_msg_id_": "x1",
            "timetag_": int(time.time() * 1000),
        },
        **fields,
    )


class TestProtocol(unittest.IsolatedAsyncioTestCase):
    def test_plain_json_and_cloud_sender(self):
        for body in ["在听吗", '{"content":"在听吗"}']:
            msg = incoming(
                body,
                from_id_="im-202",
                msg_setting_={"ext_": json.dumps({"serverExt": {"userId": 202}})},
            )
            self.assertEqual(
                im.receive(msg, "R001", "202", {"100"}, 0), ("x1", "在听吗")
            )

    def test_ignore_other_sender_echo_old_or_unknown(self):
        for raw in [
            None,
            [],
            "abc",
            incoming(from_id_="100"),
            incoming(from_id_="fake-self"),
            incoming(from_id_="203"),
            incoming(msg_type_=100),
            incoming(timetag_=2),
            incoming(client_msg_id_=""),
            incoming("x" * 501),
            incoming(" "),
            incoming(timetag_="none"),
            incoming(msg_body_='{"type":20000}', msg_attach_=""),
            incoming(msg_setting_={"ext_": {"clientExt": {"roomId": "Other"}}}),
            incoming(msg_setting_={"ext_": {"serverExt": {"userId": 100}}}),
        ]:
            with self.subTest(raw=repr(raw)[:40]):
                self.assertIsNone(
                    im.receive(raw, "R001", "202", {"100", "fake-self"}, 10)
                )

    def test_outgoing_shape(self):
        out = im.message("R001", "  晚安🌙 ", PROFILE)
        self.assertEqual(out["msg_attach_"], "晚安🌙")
        ext = json.loads(out["msg_setting_"]["ext_"])
        self.assertEqual(ext["clientExt"]["roomId"], "R001")
        self.assertEqual(ext["serverExt"]["userId"], 100)
        self.assertEqual(ext["clientExt"]["clientMsgId"], out["client_msg_id_"])
        for bad in ("", " " * 3, "a" * 501):
            with self.assertRaises(im.ChatError):
                im.message("R001", bad, PROFILE)

    def test_explicit_intent_only(self):
        for text, kind in [
            ("下一首想听甲的《春天》", "queue"),
            ("点歌 春天", "play"),
            ("帮我切歌", "next"),
            ("上一首", "previous"),
            ("下一首", "next"),
            ("你来选", "choose"),
            ("选歌 放松", "choose"),
            ("请暂停", "pause"),
            ("继续播放", "resume"),
            ("听说要暂停", "talk"),
            ("不要切歌", "talk"),
            ("退出房间", "talk"),
            ("登录", "talk"),
            ("清除记忆 确认", "talk"),
            ("我觉得这首很好听", "talk"),
        ]:
            self.assertEqual(intent(text)[0], kind)
        self.assertEqual(intent("下一首想听甲的《春天》")[1], "甲 春天")

    async def test_credentials_fail_closed(self):
        client = NcmClient(cookie="MUSIC_U=example")
        for status, payload in [
            (200, {}),
            (302, {"code": 200, "data": LOGIN}),
            (200, {"code": 503, "data": LOGIN}),
            (200, None),
            (200, {"code": 200, "data": {"accId": "1"}}),
        ]:
            client._request = AsyncMock(return_value=(status, payload, "", []))
            with self.assertRaises(NcmError):
                await client.room_im_login()
        client._request = AsyncMock(
            return_value=(200, {"code": 200, "data": LOGIN}, "", [])
        )
        self.assertEqual(await client.room_im_login(), LOGIN)
        self.assertFalse(client._request.await_args.kwargs["allow_redirects"])
        self.assertEqual(
            client._request.await_args.kwargs["params"]["bizName"],
            "music_listenTogether",
        )
        sent = client._request.await_args.kwargs["headers"]["Cookie"]
        self.assertIn("os=osx", sent)
        self.assertIn("MUSIC_U=example", sent)
        self.assertEqual(client._cookie, "MUSIC_U=example")

    async def test_guest_chat_id_from_top_level(self):
        client = NcmClient(cookie="MUSIC_U=example")
        client._api_post = AsyncMock(
            return_value={
                "code": 200,
                "data": {
                    "inRoom": True,
                    "roomInfo": {"roomId": "R001"},
                    "chatRoomId": "123456",
                },
            }
        )
        self.assertEqual(
            (await client.together_status())["roomInfo"]["chatRoomId"], "123456"
        )


class TestRoom(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        http = patch(
            "aiohttp.ClientSession._request", side_effect=AssertionError("no network")
        )
        calls = http.start()
        self.addCleanup(http.stop)
        self.addCleanup(calls.assert_not_called)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        cfg = {
            "chat_channel": "网易云",
            "data_dir": temp.name,
            "companion_enabled": False,
        }
        self.p = p = main.NeteaseTogetherPlugin(Context(), cfg)
        self.addAsyncCleanup(p.terminate)
        self.ev = AstrMessageEvent(umo="test:FriendMessage:7")
        self.ev.stop_event = lambda: None
        self.e, self.c, self.n = p.engine, p._comp, p._native
        self.e._uid = "100"
        self.e._host = {
            "roomId": "R001",
            "creatorId": "100",
            "createdAt": time.time(),
            "songIds": ["101", "102"],
            "chatRoomId": "123456",
        }
        self.e.presence = AsyncMock(return_value=HERE)
        self.e.snapshot = AsyncMock(return_value=SONG)
        self.e.idle_action = AsyncMock(return_value="")
        p.client.set_cookie("MUSIC_U=offline")
        p.client.account = AsyncMock(return_value=PROFILE)
        p.client.room_im_login = AsyncMock(return_value=LOGIN)
        p.client.lyric = AsyncMock(return_value={})
        await p._bind(self.ev, "R001")
        await self.c.observe(SONG, HERE)
        self.c.generate = AsyncMock(return_value="我也喜欢这首。")
        self.key = self.n.key = self.n._session(HERE)
        self.link = self.n.link = SimpleNamespace(
            send=AsyncMock(return_value=True), stopped=asyncio.Event()
        )
        self.n.profile = PROFILE
        self.n.ready.set()

    async def answer(self, text):
        return await self.n.respond(self.key, self.link, text)

    async def cmd(self, text):
        self.ev.message_str = "/一起听 聊天 " + text
        return "\n".join([r.payload async for r in self.p.cmd_together(self.ev)])

    async def test_mode_permissions_and_persistence(self):
        self.ev.role = "member"
        self.assertIn("管理员", await self.cmd("QQ"))
        self.assertTrue(self.n.enabled)
        self.ev.role = "admin"
        private = self.ev.unified_msg_origin
        self.ev.unified_msg_origin = "test:Group:7"
        self.assertIn("私聊", await self.cmd("QQ"))
        self.ev.unified_msg_origin = private
        self.assertIn("QQ", await self.cmd("QQ"))
        self.assertFalse(self.n.enabled)
        with patch.object(im, "environment", return_value="缺少组件"):
            self.assertIn("未切换", await self.cmd("网易云"))
            self.assertFalse(self.n.enabled)
        with patch.object(im, "environment", return_value=""):
            self.assertIn("双通道", await self.cmd("双端"))
            self.assertEqual(self.p._kv["chat_channel"], "双通道")
            self.assertNotIn("123456", await self.cmd("状态"))

    async def test_default_safe_no_connection(self):
        self.n.mode = "QQ"
        await self.n.sync(HERE)
        self.assertIsNone(self.n.task)
        self.p.client.room_im_login.assert_not_awaited()

    async def test_native_route_and_both(self):
        await self.c.chat(self.c.serial, "对方进房", "春天")
        self.link.send.assert_awaited_once()
        self.assertFalse(self.p.context.sent)
        self.n.mode = "双通道"
        self.assertTrue(
            await self.n.proactive(self.p._owner, "欢迎", self.c.serial, "双通道")
        )
        self.assertEqual(len(self.p.context.sent), 1)
        self.assertEqual(self.link.send.await_count, 2)

    async def test_session_must_be_current_and_exactly_two(self):
        for delta in [
            {"unknown": True},
            {"roomId": "other"},
            {"users": HERE["users"] + [{}]},
            {"users": [{"userId": "202"}]},
            {"partner": {"userId": "333"}},
            {"chatRoomId": "broken"},
            {"chatRoomId": "-1"},
        ]:
            self.assertIsNone(self.n._session({**HERE, **delta}))
        self.p.cfg["chat_peer_ids"] = ["203"]
        self.assertFalse(await self.n.verify(self.key, self.link))
        self.p.cfg["chat_peer_ids"] = [202]
        self.assertTrue(await self.n.verify(self.key, self.link))

    async def test_account_mismatch_before_login(self):
        self.p.client.account.return_value = {**PROFILE, "userId": "999"}
        with self.assertRaises(im.ChatError):
            await self.n._connection(self.key)
        self.p.client.room_im_login.assert_not_awaited()

    async def test_context_only_for_current_peer(self):
        self.n.history.append(("今天", "早上好"))
        self.assertIn("喜欢", await self.answer("今天好累了"))
        self.assertEqual(self.c.mood, "放松")
        prompt = self.c.generate.await_args.args[1]
        self.assertIn("春天", prompt)
        self.assertIn("早上好", prompt)
        self.assertIn("最近听过", prompt)
        self.assertNotIn("MUSIC_U", prompt)
        self.assertNotEqual(self.c.generate.await_args.kwargs["session"], self.p._owner)
        self.assertNotIn("今天好累了", str(self.p._kv))
        await self.p._forget_room()
        self.assertFalse(self.n.history)
        self.assertFalse(await self.n.send(self.key, self.link, "旧消息"))

    async def test_turned_off_memory_and_reply(self):
        self.p.cfg.update(memory_enabled=False, chat_auto_reply=False)
        self.assertIn("未开启", await self.answer("共同记忆"))
        self.assertEqual(await self.answer("我来了"), "")
        self.c.generate.assert_not_called()
        self.assertIn("春天", await self.answer("状态"))

    async def test_no_wrong_room_or_fallback_after_model(self):
        self.c.generate.return_value = "AI 消息"
        line = await self.answer("说点什么")
        self.e.presence.return_value = {**HERE, "roomId": "Other"}
        self.assertFalse(await self.n.send(self.key, self.link, line))
        self.link.send.assert_not_called()
        self.assertFalse(self.p.context.sent)

    async def test_timeout_no_resend_or_forward(self):
        self.link.send.side_effect = asyncio.TimeoutError()
        self.assertFalse(await self.n.send(self.key, self.link, "test"))
        self.link.send.assert_awaited_once()
        self.assertEqual(self.n.sent, 0)
        self.assertFalse(self.p.context.sent)

    async def test_search_then_switch(self):
        self.p.client.search_songs = AsyncMock(return_value=[SONG["song"]])
        self.e.host_set_song = AsyncMock(return_value=SONG)
        self.assertIn("春天", await self.answer("点歌 春天"))
        self.e.host_set_song.assert_awaited_once_with("101", 0)
        self.c.generate.assert_not_called()

    async def test_select_next_via_model_verified(self):
        self.p.client.daily_recommend = AsyncMock(
            return_value=[{"id": 303, "name": "第三首"}]
        )
        self.e.host_edit_list = AsyncMock(return_value=["101", "303", "102"])
        self.c.generate.return_value = "1"
        self.assertIn("第三首", await self.answer("选歌 安静的"))
        self.assertIn("安静的", self.c.generate.await_args.args[1])
        self.e.host_edit_list.assert_awaited_once()

    async def test_changed_peer_before_choosing(self):
        self.p.client.daily_recommend = AsyncMock(
            return_value=[{"id": 303, "name": "第三首"}]
        )
        self.e.host_edit_list = AsyncMock()

        async def change(*args, **kwargs):
            self.link.stopped.set()
            return "1"

        self.c.generate.side_effect = change
        self.assertIn("取消", await self.answer("选歌"))
        self.e.host_edit_list.assert_not_called()

    async def test_insert_next_does_not_drop_queue(self):
        self.p.client.search_songs = AsyncMock(
            return_value=[{"id": 303, "name": "星空"}]
        )
        self.e.host_edit_list = AsyncMock()
        self.assertIn("已排到下一首", await self.answer("下一首想听星空"))
        insert, check = self.e.host_edit_list.await_args.args
        self.assertEqual(insert(["101", "102", "303"]), ["101", "303", "102"])
        self.assertTrue(check(["101", "303", "102"]))
        self.assertFalse(check(["101", "102", "303"]))
        guard = self.e.host_edit_list.await_args.kwargs["can_commit"]
        self.assertTrue(await guard(SONG))
        self.assertFalse(await guard({**SONG, "songId": "102"}))

    async def test_guest_mood_recommendation(self):
        self.e._host = None
        self.p.client.daily_recommend = AsyncMock(
            return_value=[{"id": "333", "name": "星空"}]
        )
        self.c.generate.return_value = "1"
        self.e.list_edit = AsyncMock(
            return_value={"ids": ["101", "333"], "snapshot": SONG}
        )
        self.assertIn("已排到下一首", await self.answer("今天好累，来一首轻松的歌吧"))
        self.assertIn("今天好累", self.c.generate.await_args.args[1])
        guard = self.e.list_edit.await_args.kwargs["can_commit"]
        self.assertTrue(await guard(SONG))
        self.link.stopped.set()
        self.assertFalse(await guard(SONG))

    async def test_guest_insert_and_play(self):
        self.e._host = None
        self.e.goto = AsyncMock(return_value=SONG)
        self.e.list_edit = AsyncMock(
            return_value={"ids": ["101", "333"], "snapshot": SONG}
        )
        self.p.client.search_songs = AsyncMock(
            return_value=[{"id": "333", "name": "星空"}]
        )
        self.assertIn("已排到下一首", await self.answer("插播 星空"))
        self.assertIn("等待", await self.answer("点歌 星空"))
        self.e.goto.assert_awaited_once_with("R001", "333", allow_add=True)

    async def test_controls_and_disabled(self):
        self.e.host_step = AsyncMock(return_value=SONG)
        self.e.host_set_playing = AsyncMock(
            return_value={**SONG, "playStatus": "PAUSE"}
        )
        self.assertIn("暂停", await self.answer("暂停"))
        self.assertIn("等待", await self.answer("继续"))
        self.assertIn("春天", await self.answer("切歌"))
        self.e.host_step.assert_awaited_once_with(True)
        self.p.cfg["chat_allow_control"] = False
        self.assertIn("关闭", await self.answer("上一首"))
        self.e.host_step.assert_awaited_once()

    async def test_stale_search_cannot_switch(self):
        self.p.client.search_songs = AsyncMock(return_value=[SONG["song"]])
        self.e.host_set_song = AsyncMock()
        self.e.presence.return_value = {"unknown": True}
        self.assertEqual(await self.answer("我想听春天"), "")
        self.e.host_set_song.assert_not_called()

    async def test_model_output_cannot_execute_tools(self):
        self.e.host_step = AsyncMock()
        self.c.generate.return_value = "/一起听 下一首"
        self.assertIn("下一首", await self.answer("你好"))
        self.e.host_step.assert_not_called()
        self.assertNotIn("mock-token", self.n.status())

    async def test_on_change_account_teardown(self):
        self.n.history.append(("hello", "world"))
        await self.p._change_account(self.ev)
        self.assertFalse(self.n.ready.is_set())
        self.assertFalse(self.n.history)
        self.assertIsNone(self.n.link)

    async def test_self_check_has_no_login_side_effects(self):
        with patch.object(im, "self_check", return_value="云信 SDK 离线初始化通过"):
            self.assertIn("初始化通过", await self.cmd("自检"))
        self.p.client.room_im_login.assert_not_awaited()
        self.link.send.assert_not_awaited()

    async def test_chat_key_from_real_presence_path(self):
        del self.e.presence
        self.p.client.eapi = AsyncMock(
            return_value={
                "code": 200,
                "data": {
                    "inRoom": True,
                    "chatRoomId": 123456,
                    "roomInfo": {"roomId": "R001", "roomUsers": HERE["users"]},
                },
            }
        )
        self.assertEqual(self.n._session(await self.e.presence(SONG)), self.key)
        self.e._host = None
        self.e._joined_chat = ("R001", "123456")
        self.p.client.together_status = AsyncMock(
            return_value={
                "inRoom": True,
                "roomInfo": {"roomId": "R001", "roomUsers": HERE["users"]},
            }
        )
        self.assertEqual(self.n._session(await self.e.presence(SONG)), self.key)
        self.e._joined_chat = ("R002", "123456")
        self.assertIsNone(self.n._session(await self.e.presence(SONG)))

    async def test_provider_uses_isolated_session(self):
        del self.c.generate
        provider = SimpleNamespace(
            text_chat=AsyncMock(
                return_value=SimpleNamespace(completion_text="房间回复")
            )
        )
        self.p.context.get_using_provider = lambda owner: provider
        self.p.context.persona_manager = SimpleNamespace(
            get_default_persona_v3=AsyncMock(return_value={"prompt": "测试人设"})
        )
        self.assertEqual(await self.answer("说说这首歌"), "房间回复")
        call = provider.text_chat.await_args.kwargs
        self.assertEqual(call["system_prompt"], "测试人设")
        self.assertNotEqual(call["session_id"], self.p._owner)
        self.assertEqual(call["contexts"], [])

    async def test_guest_write_guard_checks_before_commit(self):
        self.e._host = None
        self.e.snapshot.return_value = {
            **SONG,
            "versions": [],
            "playMode": "ORDER_LOOP",
        }
        self.p.client.together_report_list = AsyncMock()
        self.e._bump_versions = AsyncMock(return_value=[])
        from together import TogetherError

        with self.assertRaises(TogetherError):
            await self.e.list_edit(
                "R001", "insert", "333", can_commit=AsyncMock(return_value=False)
            )
        self.p.client.together_report_list.assert_not_awaited()

    async def test_unknown_presence_disconnects_chat(self):
        await self.n.sync({"unknown": True})
        self.assertFalse(self.n.ready.is_set())
        self.assertIsNone(self.n.key)

    async def test_channel_change_discards_old_proactive_reply(self):
        async def switch(*args, **kwargs):
            self.n.mode = "QQ"
            return "旧的回复"

        self.c.generate.side_effect = switch
        await self.c.chat(self.c.serial, "对方进房", "春天")
        self.link.send.assert_not_awaited()
        self.assertFalse(self.p.context.sent)

    async def test_real_subprocess_fixture_full_roundtrip(self):
        node = shutil.which("node")
        if (
            not node
            or subprocess.check_output(
                [node, "-p", "process.versions.node.split('.')[0]"]
            ).strip()
            != b"22"
        ):
            if os.environ.get("GITHUB_ACTIONS"):
                self.fail("CI needs Node.js 22")
            self.skipTest("进程集成测试需要 Node.js 22")
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "聊天 测试"
            sdk = base / "node_modules" / "node-nim"
            sdk.mkdir(parents=True)
            shutil.copyfile(ROOT / "tests" / "nim_stub.cjs", sdk / "index.js")
            for file in ("sidecar.mjs", "ticket.mjs"):
                shutil.copyfile(im.BASE / file, base / file)
            with (
                patch.object(im, "BASE", base),
                patch.object(im, "environment", return_value=""),
            ):
                await self.n.stop()
                await self.p._maintenance()
                try:
                    await asyncio.wait_for(self.n.ready.wait(), 15)
                    link, key = self.n.link, self.n.key
                    for _ in range(250):
                        if self.n.sent:
                            break
                        await asyncio.sleep(0.02)
                    self.assertEqual(self.n.received, 1)
                    self.assertEqual(self.n.sent, 1)
                    self.c.generate.assert_awaited_once()
                    self.assertIn("这首歌真好听", self.c.generate.await_args.args[1])
                    self.assertFalse(self.p.context.sent)
                    self.assertFalse(await self.n.send(key, link, "拒收"))
                    self.assertEqual(self.n.sent, 1)
                    await self.n.send(key, link, "断线")
                    await asyncio.wait_for(link.stopped.wait(), 5)
                    self.assertFalse(self.n.valid(key, link))
                    self.assertNotIn("mock-token", str(self.p._kv))
                    for _ in range(100):
                        if "重试" in self.n.reason:
                            break
                        await asyncio.sleep(0.03)
                    self.assertIn("重试", self.n.reason)
                    self.assertIsNotNone(link.proc.poll())
                    await self.n.stop()
                    await self.p._maintenance()
                    await asyncio.wait_for(self.n.ready.wait(), 15)
                    await asyncio.sleep(0.1)
                    self.assertEqual(self.n.received, 0)  # 断线重连不能再次消费同一条
                    self.assertEqual(self.p.client.room_im_login.await_count, 2)
                finally:
                    await self.n.stop()
