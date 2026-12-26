"""不访问真实 QQ、云信或模型。覆盖原生消息入队、身份隔离、控制、历史和回发。"""

import asyncio
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from astrbot.api.event import AstrMessageEvent, MessageChain
from astrbot.api.message_components import Image, Plain
from astrbot.api.star import Context

import main
import ncm_astrbot as bridge
from ncm_room_chat import intent

HERE = {
    "roomId": "R001",
    "chatRoomId": "123456",
    "partner": {"userId": "202"},
    "users": [{"userId": "100"}, {"userId": "202"}],
}
SONG = {
    "roomId": "R001",
    "songId": "101",
    "song": {"name": "春天"},
    "playStatus": "PLAY",
}


class History:
    def __init__(self):
        self.db = self
        self.sessions = {}
        self.entries = []

    async def get_platform_session_by_id(self, sid):
        return self.sessions.get(sid)

    async def create_platform_session(self, **kwargs):
        s = SimpleNamespace(**kwargs)
        self.sessions[s.session_id] = s
        return s

    async def update_platform_session(self, sid):
        assert sid in self.sessions

    async def insert(self, **kwargs):
        self.entries.append(kwargs)


class NativePipeline(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        guard = patch(
            "aiohttp.ClientSession._request", side_effect=AssertionError("禁止联网")
        )
        network = guard.start()
        self.addCleanup(guard.stop)
        self.addCleanup(network.assert_not_called)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ctx = Context()
        self.queue = asyncio.Queue()
        ctx.get_event_queue = lambda: self.queue
        ctx.get_config = lambda: {"dashboard": {"username": "test"}}
        self.history = ctx.message_history_manager = History()
        ctx.get_using_provider = Mock(return_value=object())
        self.p = p = main.NeteaseTogetherPlugin(
            ctx,
            {
                "data_dir": tmp.name,
                "chat_channel": "网易云",
                "companion_enabled": False,
            },
        )
        self.addAsyncCleanup(p.terminate)
        self.ev = AstrMessageEvent(umo="qq:FriendMessage:7")
        p.client.set_cookie("MUSIC_U=stub")
        p.engine._uid = "100"
        p.engine._host = dict(roomId="R001", creatorId="100", createdAt=time.time())
        p.engine.presence = AsyncMock(return_value=HERE)
        p.engine.snapshot = AsyncMock(return_value=SONG)
        p.engine.host_step = AsyncMock(return_value=SONG)
        await p._bind(self.ev, "R001")
        self.n = p._native
        p._comp.peer = "202"
        p._comp.generate = AsyncMock(
            side_effect=AssertionError("不能绕开原生事件调用模型")
        )
        self.key = self.n.key = self.n._session(HERE)
        self.link = self.n.link = SimpleNamespace(
            send=AsyncMock(return_value=True), stopped=asyncio.Event()
        )
        self.n.ready.set()

    async def cmd(self, text, ev=None):
        ev = ev or self.ev
        ev.message_str = "/一起听 聊天 " + text
        return "".join([x.payload async for x in self.p.cmd_together(ev)])

    def event(self, text="你好", shared=False):
        return bridge.RoomEvent(self.n, self.key, self.link, text, shared)

    async def handle(self, event):
        return [x.payload async for x in self.p.on_native_room_message(event)]

    async def test_identity_needs_explicit_matching_private_owner(self):
        self.assertIn("当前听友", await self.cmd("绑定"))
        self.assertIn("不一致", await self.cmd("绑定 203"))
        self.assertIn(
            "管理员",
            await self.cmd(
                "绑定 202", AstrMessageEvent(role="member", umo=self.p._owner)
            ),
        )
        self.assertIn(
            "私聊",
            await self.cmd("绑定 202", AstrMessageEvent(umo="qq:GroupMessage:1")),
        )
        self.assertIn(
            "本私聊",
            await self.cmd("绑定 202", AstrMessageEvent(umo="qq:FriendMessage:8")),
        )
        self.assertFalse(await bridge.linked(self.p, self.key))
        self.assertIn("已绑定", await self.cmd("绑定 202"))
        self.assertTrue(await bridge.linked(self.p, self.key))
        self.assertIn("解除", await self.cmd("解绑"))
        self.assertFalse(await bridge.linked(self.p, self.key))

    async def test_shared_session_never_inherits_admin(self):
        await self.cmd("绑定 202")
        e = self.event(shared=True)
        e.role = "admin"
        self.p.cfg["admins"] = [e.get_sender_id()]
        self.assertEqual(e.unified_msg_origin, self.p._owner)
        self.assertFalse(self.p._is_admin(e))
        self.assertFalse(e.is_admin())
        self.assertFalse(e.get_extra("_api_key_allow_admin_role"))
        self.assertEqual(await self.cmd("解绑", e), "")
        self.assertTrue(await bridge.linked(self.p, self.key))

    async def test_event_bus_roundtrip_and_webchat_history(self):
        await self.cmd("绑定 202")
        task = asyncio.create_task(
            bridge.dispatch(self.n, self.key, self.link, "在听吗")
        )
        e = await asyncio.wait_for(self.queue.get(), 2)
        self.assertIsInstance(e, bridge.RoomEvent)
        self.assertEqual(e.unified_msg_origin, self.p._owner)
        self.assertEqual(await self.handle(e), [])
        await e.send(MessageChain([Plain("在呢")]))
        e.cleanup_temporary_local_files()
        await asyncio.wait_for(task, 2)
        self.assertFalse(e.active())
        self.p._comp.generate.assert_not_awaited()
        self.assertFalse(self.p.context.sent)
        self.assertEqual(self.link.send.await_args.args[0]["msg_attach_"], "在呢")
        self.assertEqual(
            [r["content"]["type"] for r in self.history.entries], ["user", "bot"]
        )
        self.assertEqual(len(self.history.sessions), 1)
        self.assertEqual(
            self.history.entries[0]["user_id"], self.history.entries[1]["user_id"]
        )

    async def test_isolated_not_shared_and_late_response_is_dropped(self):
        task = asyncio.create_task(bridge.dispatch(self.n, self.key, self.link, "你好"))
        e = await asyncio.wait_for(self.queue.get(), 2)
        self.assertNotEqual(e.unified_msg_origin, self.p._owner)
        self.n.link = None
        await e.send(MessageChain([Plain("不能发送")]))
        e.cleanup_temporary_local_files()
        await task
        self.link.send.assert_not_awaited()
        self.assertEqual(len(self.history.entries), 1)

    async def test_natural_controls_and_negative_examples(self):
        for text in (
            "切换下一首吧",
            "宝宝，帮我切下一首吧！",
            "切换到下一曲呀",
            "下一首",
            "换一首呗",
        ):
            self.assertEqual(intent(text)[0], "next", text)
        for text in (
            "不要切换下一首吧",
            "如果我说下一首",
            "别给我切歌",
            "这句‘切歌’是什么意思",
            "先不要暂停",
        ):
            self.assertEqual(intent(text)[0], "talk", text)
        self.assertEqual(intent("下一首想听海阔天空")[0], "queue")
        self.assertEqual(intent("切换上一首吧")[0], "previous")

    async def test_preexecuted_action_only_once_with_persona(self):
        e = self.event("切换下一首吧")
        self.assertEqual(await self.handle(e), [])
        self.p.engine.host_step.assert_awaited_once_with(True)
        req = SimpleNamespace(system_prompt="人设-模拟", func_tool=None)
        await self.p.inject_room_context(e, req)
        self.assertTrue(req.system_prompt.startswith("人设-模拟"))
        self.assertIn("本轮操作已处理", req.system_prompt)
        await self.p.tool_together_control(e, "next")
        self.p.engine.host_step.assert_awaited_once()

    async def test_control_without_model_still_works(self):
        self.p.context.get_using_provider.return_value = None
        self.assertTrue(await self.handle(self.event("切换下一首吧")))
        self.p.engine.host_step.assert_awaited_once()

    async def test_tool_permissions_and_sharing_are_scoped(self):
        tools = SimpleNamespace(
            tools=[
                SimpleNamespace(name=k)
                for k in (
                    "netease_together_control",
                    "netease_login_qr",
                    "ordinary_weather",
                    "netease_together_create",
                )
            ]
        )
        for shared in [False, True]:
            if shared:
                await self.cmd("绑定 202")
            req = SimpleNamespace(system_prompt="", func_tool=tools)
            await self.p.inject_room_context(self.event(shared=shared), req)
            names = [t.name for t in req.func_tool.tools]
            self.assertEqual("ordinary_weather" in names, shared)
            self.assertIn("netease_together_control", names)
            self.assertNotIn("netease_together_create", names)
            self.assertNotIn("netease_login_qr", names)
            self.assertEqual(len(tools.tools), 4)

    async def test_model_tool_still_checks_room_and_serializes(self):
        e = self.event("这首不太喜欢，换个曲子听")
        await asyncio.gather(
            self.p.tool_together_control(e, "next"),
            self.p.tool_together_control(e, "next"),
        )
        self.p.engine.host_step.assert_awaited_once()
        self.p.engine.presence.return_value = {"unknown": True}
        await self.p.tool_together_control(self.event(), "next")
        self.p.engine.host_step.assert_awaited_once()

    async def test_control_switch_blocks_shortcut_and_agent(self):
        self.p.cfg["chat_allow_control"] = False
        self.assertIn("关闭", str(await self.handle(self.event("下一首"))))
        self.assertIn("关闭", await self.p.tool_together_control(self.event(), "next"))
        self.p.engine.host_step.assert_not_awaited()

    async def test_stream_merges_and_never_sends_reasoning_or_credentials(self):
        e = self.event()

        async def stream():
            for text, kind in [
                ("秘密", "reasoning"),
                ("你好", "plain"),
                ("呀", "plain"),
            ]:
                part = MessageChain([Plain(text)])
                part.type = kind
                yield part

        await e.send_streaming(stream())
        await e.send(MessageChain([Image("file")]))
        await e.send(MessageChain([Plain("MUSIC_U=stub")]))
        self.link.send.assert_awaited_once()
        self.assertEqual(self.link.send.await_args.args[0]["msg_attach_"], "你好呀")

    async def test_archive_scope_and_disable(self):
        from dataclasses import replace

        for key in [
            self.key,
            replace(self.key, peer="303"),
            replace(self.key, uid="500"),
            replace(self.key, owner="qq:FriendMessage:9"),
        ]:
            await bridge.archive(self.n, key, "user", "前一条")
        self.assertEqual(len(self.history.sessions), 4)
        self.p.cfg["chat_save_history"] = False
        await bridge.archive(self.n, self.key, "user", "不记录")
        self.assertEqual(len(self.history.entries), 4)

    async def test_no_ack_no_reply_record(self):
        self.link.send.return_value = False
        await self.event().send(MessageChain([Plain("未确认")]))
        self.assertFalse(self.history.entries)

    async def test_archive_failure_does_not_block_native_delivery(self):
        self.history.insert = AsyncMock(side_effect=RuntimeError("offline"))
        await self.event().send(MessageChain([Plain("正常发送")]))
        self.assertTrue(self.n.archive_error)
        self.link.send.assert_awaited_once()

    async def test_receive_burst_while_first_turn_busy_and_disconnect(self):
        p = self.p
        p.client.account = AsyncMock(return_value={"loggedIn": True, "userId": "100"})
        p.client.room_im_login = AsyncMock(return_value={"accId": "self"})
        link = self.link
        link.close = AsyncMock()
        link.connect = AsyncMock()
        new_link = asyncio.Event()
        self.n.ready.clear()

        def fake(node, accept):
            link.accept = accept
            new_link.set()
            return link

        with (
            patch("ncm_room_chat.im.Bridge", side_effect=fake),
            patch("ncm_room_chat.im.receive", side_effect=lambda raw, *a: raw),
        ):
            worker = asyncio.create_task(self.n._connection(self.key))
            await asyncio.wait_for(new_link.wait(), 2)
            await asyncio.wait_for(self.n.ready.wait(), 2)
            for i in [0, 0, 1, 2, 3, 4]:
                link.accept((str(i), "对话" + str(i)))
            event = await asyncio.wait_for(self.queue.get(), 2)
            self.assertEqual(event.message_str, "对话0")
            link.stopped.set()
            await asyncio.wait_for(worker, 3)
            self.assertEqual(self.n.received, 5)
            self.assertEqual(len(self.history.entries), 5)
            self.assertEqual(
                [r["content"]["message"][0]["text"] for r in self.history.entries],
                ["对话" + str(i) for i in range(5)],
            )
            self.assertFalse(event.active())
            link.send.assert_not_awaited()

    async def test_pending_message_cannot_gain_shared_identity(self):
        earlier = time.perf_counter() - 1
        await self.cmd("绑定 202")
        await bridge.dispatch(
            self.n, self.key, self.link, "旧消息", recorded=True, received_at=earlier
        )
        self.assertTrue(self.queue.empty())

    async def test_chat_disabled_keeps_control(self):
        self.p.cfg["chat_auto_reply"] = False
        e = self.event("你好")
        self.assertEqual(await self.handle(e), [])
        self.assertTrue(e.is_stopped())
        self.assertTrue(await self.handle(self.event("切换下一首吧")))

    async def test_same_peer_reconnect_keeps_history_scope(self):
        from dataclasses import replace

        await bridge.archive(self.n, self.key, "user", "之前")
        await bridge.archive(
            self.n, replace(self.key, room="other", chat="987654"), "bot", "之后"
        )
        self.assertEqual(len(self.history.sessions), 1)
        self.assertEqual(len(self.history.entries), 2)

    async def test_archive_does_not_write_to_another_dashboard_user(self):
        await bridge.archive(self.n, self.key, "user", "之前")
        next(iter(self.history.sessions.values())).creator = "different"
        await bridge.archive(self.n, self.key, "bot", "之后")
        self.assertTrue(self.n.archive_error)
        self.assertEqual(len(self.history.entries), 1)

    def fake_lrc(self, at=12.25):
        self.p.engine.snapshot.return_value = dict(SONG, elapsed=at, duration=90)
        self.p.client.lyric = AsyncMock(
            return_value={
                "lyric": "[00:02]作曲：TEST\n[00:04.20]STUB_A\n[00:12.25]STUB_B\n[00:15]\n[00:25]STUB_C"
            }
        )

    async def prompt_at(self, at, *, event=None, **changes):
        self.p.engine.snapshot.return_value = dict(SONG, elapsed=at, **changes)
        req = SimpleNamespace(system_prompt="PERSONA", func_tool=None)
        await self.p.inject_room_context(event or self.event("这句什么意思"), req)
        return req.system_prompt

    async def test_timed_lyric_uses_position_not_first_or_future(self):
        self.fake_lrc()
        a = await self.prompt_at(12.249)
        b = await self.prompt_at(12.25)
        self.assertIn("STUB_A", a)
        self.assertNotIn("STUB_B", a)
        self.assertIn("STUB_B", b)
        self.assertNotIn("STUB_A", b)
        self.assertNotIn("STUB_C", b)
        self.assertIn("0:12", b)
        self.assertTrue(b.startswith("PERSONA"))
        self.p.client.lyric.assert_awaited_once_with("101")

    async def test_no_premature_or_false_lyric(self):
        self.fake_lrc()
        for at in [0, 2.4, 15, 20, 45, 90, -1, None, float("nan")]:
            with self.subTest(at=at):
                prompt = await self.prompt_at(at, duration=90)
                self.assertNotIn("STUB_", prompt)
                self.assertNotIn("作曲：TEST", prompt)
        self.assertNotIn("STUB_", await self.prompt_at(5, hostUnknown=True))
        self.assertNotIn("STUB_", await self.prompt_at(5, roomId="R002"))
        self.assertNotIn("STUB_", await self.prompt_at(5, songId=""))

    async def test_pause_seek_track_change(self):
        self.fake_lrc()
        paused = dict(SONG, elapsed=12.4, playStatus="PAUSE")
        msg = await self.p.engine.lyric_context(paused)
        self.assertIn("暂停位置", msg)
        self.assertIn("STUB_B", msg)
        self.assertIn("STUB_A", await self.prompt_at(6))
        self.p.client.lyric.return_value = {"lyric": "[00:05]NEW_TRACK"}
        changed = await self.prompt_at(6, songId="102")
        self.assertIn("NEW_TRACK", changed)
        self.assertNotIn("STUB_", changed)
        self.assertEqual(self.p.client.lyric.await_count, 2)

    async def test_owner_refreshes_without_reusing_ten_second_prompt(self):
        self.fake_lrc()
        self.p.engine.presence.return_value = dict(
            HERE, partner={"userId": "202", "nickname": "TEST"}
        )
        self.assertIn("STUB_A", await self.prompt_at(6, event=self.ev))
        self.assertIn("STUB_B", await self.prompt_at(12.4, event=self.ev))
        self.assertEqual(self.p.engine.snapshot.await_count, 2)
        self.p.engine.presence.assert_awaited_once()
        self.assertIn("STUB_B", await self.p.tool_current_lyric(self.ev))
        outsider = AstrMessageEvent(role="member", umo="qq:FriendMessage:999")
        self.assertEqual(await self.prompt_at(5, event=outsider), "PERSONA")
        self.assertNotIn("STUB_", await self.p.tool_current_lyric(outsider))

    async def test_current_tool_read_only_and_scoped(self):
        self.fake_lrc()
        self.p.cfg["chat_allow_control"] = False
        name = "netease_together_current_lyric"
        for shared in [False, True]:
            if shared:
                await self.cmd("绑定 202")
            event = self.event(shared=shared)
            req = SimpleNamespace(
                func_tool=SimpleNamespace(
                    tools=[
                        SimpleNamespace(name=s)
                        for s in (name, "netease_together_control", "netease_login_qr")
                    ]
                )
            )
            await self.p.inject_room_context(event, req)
            self.assertIn("STUB_B", req.system_prompt)
            self.assertEqual([tool.name for tool in req.func_tool.tools], [name])
            self.assertIn("STUB_B", await self.p.tool_current_lyric(event))
        self.p.engine.presence.return_value = {"unknown": True}
        self.assertNotIn("STUB_B", await self.p.tool_current_lyric(event))
        self.p.engine.host_step.assert_not_awaited()

    async def test_room_change_while_loading_drops_result(self):
        self.fake_lrc()

        async def disconnect(*args):
            self.n.link = None
            return {"lyric": "[00:12]STALE"}

        self.p.client.lyric.side_effect = disconnect
        self.assertNotIn("STALE", await self.p.tool_current_lyric(self.event()))

    async def test_timeout_keeps_normal_prompt_and_recovers(self):
        self.fake_lrc()
        self.p.client.lyric.side_effect = asyncio.TimeoutError()
        result = await self.prompt_at(5)
        self.assertIn("同步歌词暂不可用", result)
        self.assertIn("春天", result)
        self.assertTrue(result.startswith("PERSONA"))
        self.p.client.lyric.side_effect = None
        self.assertIn("STUB_A", await self.prompt_at(5))

    async def test_untimed_lyric_not_guessed_or_refetched(self):
        self.fake_lrc()
        self.p.client.lyric.return_value = {"lyric": "NO_TIMESTAMP"}
        for at in (5, 14):
            msg = await self.prompt_at(at)
            self.assertIn("没有带时间标记", msg)
            self.assertNotIn("NO_TIMESTAMP", msg)
        self.p.client.lyric.assert_awaited_once()

    async def test_injection_switch_is_respected(self):
        self.fake_lrc()
        self.p.cfg["inject_room_context"] = False
        self.assertNotIn("STUB_", await self.prompt_at(5))
        self.assertEqual(await self.prompt_at(6, event=self.ev), "PERSONA")
        self.p.client.lyric.assert_not_awaited()

    async def test_proactive_and_legacy_use_current_position(self):
        self.fake_lrc()
        c = self.p._comp
        c.generate = AsyncMock(return_value="SKIP")
        c.scope, c.sid = "test-scope", "101"
        await c.chat(c.serial, "对方进房", "春天", self.p.engine.snapshot.return_value)
        self.assertIn("STUB_B", c.generate.await_args.args[1])
        await self.n.respond(self.key, self.link, "这句怎么理解")
        self.assertIn("STUB_B", c.generate.await_args.args[1])
        self.assertEqual(c.generate.await_count, 2)
        self.link.send.assert_not_awaited()

    async def test_manual_lyric_marks_only_valid_current_line(self):
        self.fake_lrc()

        async def command(at):
            self.p.engine.snapshot.return_value = dict(SONG, elapsed=at)
            return "".join(
                x.payload
                for x in [r async for r in self.p._dispatch_together(self.ev, "歌词")]
            )

        for at in (0, 2.2, 16, 48):
            text = await command(at)
            self.assertNotIn("▶", text)
            self.assertNotIn("STUB_", text)
        text = await command(12.25)
        self.assertIn("STUB_B", next(s for s in text.splitlines() if s.startswith("▶")))
        self.assertNotIn("STUB_A", text)
        self.assertIn("STUB_C", text)

    async def test_watcher_does_not_announce_early_or_stale_lines(self):
        self.fake_lrc()
        self.p.cfg["auto_watch"] = True
        await self.p._add_watcher(self.ev)
        for at in (0, 12.25, 15):
            await self.p._push_watchers(dict(SONG, elapsed=at))
        sent = [msg.chain[0].text for _, msg in self.p.context.sent]
        self.assertEqual(len(sent), 3)
        self.assertNotIn("STUB_", sent[0])
        self.assertIn("STUB_B", sent[1])
        self.assertNotIn("STUB_", sent[2])
        self.p.client.lyric.assert_awaited_once()

    async def test_instrumental_marker_is_not_a_sung_line(self):
        self.fake_lrc()
        self.p.client.lyric.return_value = {"lyric": "[00:00.00]纯音乐，请欣赏"}
        text = await self.prompt_at(5)
        self.assertNotIn("纯音乐，请欣赏", text)
        self.assertIn("没有可靠的歌词行", text)
