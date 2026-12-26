"""多客户双端绑定和撤销。复用原生事件夹具，全程离线。"""

import asyncio
import re
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from astrbot.api.event import AstrMessageEvent, MessageChain
from astrbot.api.message_components import Plain

import ncm_astrbot as bridge
from ncm_companion import scope_key
from ncm_identity import Customers, qq_origin
import test_v260 as base


def qq(uid="51", **kwargs):
    return AstrMessageEvent(
        sender_id=uid, role="member", umo=kwargs.get("umo", "qq:FriendMessage:" + uid)
    )


class CustomersTest(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = base.NativePipeline.asyncSetUp

    async def cmd(self, text, user="51"):
        ev = qq(user) if isinstance(user, str) else user
        ev.message_str = "/一起听 " + text
        return "".join([item.payload async for item in self.p.cmd_together(ev)])

    async def issue(self, user="51"):
        response = await self.cmd("绑定", user)
        self.assertIn("3 分钟", response)
        return re.search(r"绑定 ([0-9]{8})", response)[1]

    async def verify(self, code, when=None):
        await bridge.dispatch(
            self.n, self.key, self.link, "绑定 " + code, received_at=when
        )
        return self.link.send.await_args.args[0]["msg_attach_"]

    async def bind(self, user="51"):
        code = await self.issue(user)
        self.assertIn("验证成功", await self.verify(code))
        self.assertIn("已绑定", await self.cmd("确认绑定", user))
        return code

    async def switch(self, peer="303", room="R001", owner="qq:FriendMessage:7"):
        p = self.p
        p._owner, p._room_id = owner, room
        p.engine._host["roomId"] = room
        live = dict(
            base.HERE,
            roomId=room,
            partner={"userId": peer},
            users=[{"userId": "100"}, {"userId": peer}],
        )
        p.engine.presence.return_value = live
        await p._comp.switch_listener(peer)
        self.key = self.n.key = self.n._session(live)
        self.link = self.n.link = SimpleNamespace(
            send=AsyncMock(return_value=True), stopped=asyncio.Event()
        )
        self.n.ready.set()

    async def test_two_sided_confirmation_and_no_challenge_in_history(self):
        self.assertIn("尚未验证", await self.cmd("确认绑定"))
        code = await self.issue()
        self.assertIn("验证成功", await self.verify(code))
        self.assertIn("无效", await self.verify(code))
        self.assertIn("尚未验证", await self.cmd("确认绑定", "52"))
        self.assertFalse(await bridge.linked(self.p, self.key))
        self.assertIn("202", await self.cmd("绑定状态"))
        self.assertIn("已绑定", await self.cmd("确认绑定"))
        self.assertEqual(await bridge.route(self.p, self.key), qq().unified_msg_origin)
        self.assertNotIn(code, repr(self.p._kv))
        self.assertFalse(self.history.entries)
        self.assertTrue(self.queue.empty())
        self.assertFalse(self.n.customers.pending)

    async def test_group_another_adapter_or_inconsistent_sender_is_refused(self):
        for umo in (
            "qq:GroupMessage:51",
            "webchat:FriendMessage:51",
            "qq:FriendMessage:52",
        ):
            ev = qq(umo=umo)
            self.assertIn("私聊", await self.cmd("绑定", ev))
        ev = qq()
        ev.get_platform_name = lambda: "netease_together"
        self.assertFalse(qq_origin(ev))
        self.assertFalse(self.n.customers.pending)

    async def test_challenge_expiry_replacement_and_queue_replay(self):
        with patch("ncm_identity.secrets.randbelow", side_effect=[67, 78]):
            old = await self.issue()
            code = await self.issue()
        self.assertIn("无效", await self.verify(old))
        self.assertIn("无效", await self.verify(code, time.perf_counter() - 10))
        self.n.customers.pending[code].issued -= 181
        self.assertIn("无效", await self.verify(code))
        self.assertNotIn(code, self.n.customers.pending)

    async def test_cooldown_and_wrong_room(self):
        code = await self.issue()
        other = "1" * 8 if code != "1" * 8 else "2" * 8
        for _ in range(5):
            self.assertIn("无效", await self.verify(other))
        self.assertIn("过多", await self.verify(code))
        await self.switch("202", "R002")
        self.n.customers.retry_at = 0
        self.assertIn("无效", await self.verify(code))
        self.assertFalse(await bridge.linked(self.p, self.key))

    async def test_room_presence_rechecked_on_confirmation(self):
        code = await self.issue()
        await self.verify(code)
        self.p.engine.presence.return_value = {"unknown": True}
        self.assertIn("变化", await self.cmd("确认绑定"))
        self.assertFalse(await bridge.linked(self.p, self.key))

    async def test_competing_requests_cannot_replace_customer(self):
        for user in ("51", "52"):
            await self.verify(await self.issue(user))
        results = await asyncio.gather(self.cmd("确认绑定"), self.cmd("确认绑定", "52"))
        self.assertEqual(sum("已绑定" in x for x in results), 1)
        self.assertEqual(await bridge.route(self.p, self.key), qq().unified_msg_origin)
        self.assertIn("先用原 QQ", await self.verify(await self.issue("52")))
        self.assertIn(
            "不能覆盖", await bridge.bind_peer(self.n, self.p._owner, "绑定 202")
        )
        self.assertIn("未绑定", await self.cmd("解绑", "52"))
        self.assertTrue(await bridge.linked(self.p, self.key))

    async def test_restart_room_change_and_management_transfer(self):
        await self.bind()
        self.n.customers = Customers(self.n)
        await self.switch("202", "R003", "qq:GroupMessage:8")
        self.assertEqual(await bridge.route(self.p, self.key), qq().unified_msg_origin)
        self.assertEqual(self.p._comp.destination, qq().unified_msg_origin)
        self.assertFalse(await self.n.customers.route("999", "202", self.p._owner))
        self.assertIn("已绑定", await self.cmd("绑定状态"))

    async def test_messages_keep_real_destination_and_no_admin_role(self):
        await self.bind()
        task = asyncio.create_task(
            bridge.dispatch(self.n, self.key, self.link, "继续聊")
        )
        ev = await asyncio.wait_for(self.queue.get(), 2)
        self.assertEqual(ev.unified_msg_origin, qq().unified_msg_origin)
        self.assertEqual(ev.get_sender_id(), "51")
        self.assertNotEqual(ev.unified_msg_origin, self.p._owner)
        self.assertFalse(self.p._is_admin(ev))
        await ev.send(MessageChain([Plain("接着说")]))
        self.assertEqual(self.link.send.await_args.args[0]["msg_attach_"], "接着说")
        self.assertFalse(self.p.context.sent)
        ev.cleanup_temporary_local_files()
        await task

    async def test_bound_qq_tools_and_permission_limits(self):
        await self.bind()
        ev = qq()
        req = SimpleNamespace(
            system_prompt="角色",
            func_tool=SimpleNamespace(
                tools=[
                    SimpleNamespace(name=x)
                    for x in (
                        "ordinary",
                        "netease_login_qr",
                        "netease_listening_memory",
                        "netease_together_control",
                    )
                ]
            ),
        )
        await self.p.inject_room_context(ev, req)
        self.assertIn("春天", req.system_prompt)
        self.assertEqual(
            [t.name for t in req.func_tool.tools],
            ["ordinary", "netease_listening_memory", "netease_together_control"],
        )
        await self.p.tool_together_control(ev, "next")
        await self.p.tool_together_control(ev, "next")
        self.p.engine.host_step.assert_awaited_once()
        self.assertIn("管理员", await self.cmd("接管"))
        self.assertIn("管理员", await self.cmd("建房"))
        self.assertIn("管理员", await self.cmd("退出"))
        self.assertFalse(self.p._is_admin(ev))
        self.p.cfg["chat_allow_control"] = False
        self.assertIn("关闭", await self.cmd("下一首"))
        self.p.engine.host_step.assert_awaited_once()

    async def test_two_books_mood_lyrics_and_controls_never_cross(self):
        await self.bind()
        comp = self.p._comp
        first = comp.key
        comp.note_mood("我累了")
        await self.p.put_kv_data(
            first, {"plays": 1, "recent": [{"id": "1", "title": "A专属"}]}
        )
        self.assertIn("A专属", await self.n.memory(self.key))
        await self.switch()
        self.assertFalse(comp.mood)
        self.assertFalse(await bridge.linked(self.p, self.key))
        self.assertIn("202", await self.cmd("绑定"))
        await self.bind("52")
        self.assertNotEqual(comp.key, first)
        await self.p.put_kv_data(
            comp.key, {"plays": 1, "recent": [{"id": "2", "title": "B专属"}]}
        )
        self.assertNotIn("A专属", await self.n.memory(self.key))
        self.assertIn("B专属", await self.cmd("记忆", "52"))
        self.assertIn("A专属", await self.cmd("记忆"))
        req = SimpleNamespace(system_prompt="人设", func_tool=None)
        await self.p.inject_room_context(qq(), req)
        self.assertIn("A专属", req.system_prompt)
        self.assertNotIn("B专属", req.system_prompt)
        self.assertNotIn("春天", req.system_prompt)
        await self.cmd("下一首")
        self.p.engine.host_step.assert_not_awaited()
        await self.cmd("下一首", "52")
        self.p.engine.host_step.assert_awaited_once()
        await self.switch("202")
        self.assertEqual(comp.key, first)
        self.assertIn("A专属", await self.n.memory(self.key))

    async def test_unbind_expires_queued_actions_and_delayed_send(self):
        await self.bind()
        before = time.perf_counter()
        ev = await bridge.customer_event(self.p, qq())
        self.link.send.reset_mock()
        self.assertIn("解除", await self.cmd("解绑"))
        self.assertFalse(ev.active())
        await ev.send(MessageChain([Plain("迟到内容")]))
        await ev.execute("next")
        self.p.engine.host_step.assert_not_awaited()
        self.link.send.assert_not_awaited()
        await bridge.dispatch(self.n, self.key, self.link, "旧消息", received_at=before)
        self.assertTrue(self.queue.empty())
        self.assertFalse(await bridge.linked(self.p, self.key))

    async def test_unbind_without_active_room_does_not_affect_current_listener(self):
        await self.bind()
        await self.switch()
        await self.bind("52")
        guard = await bridge.customer_event(self.p, qq("52"))
        self.assertIn("解除", await self.cmd("解绑"))
        self.assertTrue(guard.active())
        self.assertEqual(
            await bridge.route(self.p, self.key), qq("52").unified_msg_origin
        )
        self.n.key = None
        self.assertIn("解除", await self.cmd("解绑", "52"))

    async def test_dual_proactive_is_personal_and_old_serial_is_blocked(self):
        await self.bind()
        self.n.mode = "双通道"
        serial = self.p._comp.serial
        await self.n.proactive(self.p._owner, "欢迎", serial, "双通道")
        self.assertEqual(self.p.context.sent[0][0], qq().unified_msg_origin)
        await self.switch()
        self.assertFalse(
            await self.n.proactive(self.p._owner, "旧回复", serial, "双通道")
        )
        self.assertEqual(len(self.p.context.sent), 1)
        self.link.send.assert_not_awaited()

    async def test_corrupt_binding_index_fails_closed(self):
        await self.bind()
        value = self.p._kv[scope_key("native_customers_v1", "100")]
        value["303"] = qq().unified_msg_origin
        self.assertIsNone(await bridge.customer_event(self.p, qq()))
        self.assertIn("无法确认", await self.cmd("绑定状态"))

    async def test_concurrent_qq_calls_cannot_double_skip(self):
        await self.bind()
        ev = qq()

        async def slow(*args):
            await asyncio.sleep(0)
            return base.HERE

        self.p.engine.presence.side_effect = slow
        await asyncio.gather(
            *(self.p.tool_together_control(ev, "next") for _ in range(2))
        )
        self.p.engine.host_step.assert_awaited_once()

    async def test_bound_admin_remains_a_member_in_room(self):
        self.p.cfg["admins"] = ["51"]
        await self.bind()
        ev = await bridge.customer_event(self.p, qq())
        self.assertEqual(ev.unified_msg_origin, qq().unified_msg_origin)
        self.assertNotEqual(ev.get_sender_id(), "51")
        self.assertFalse(ev.is_admin())
        self.assertFalse(self.p._is_admin(ev))

    async def test_failed_binding_write_does_not_report_success(self):
        await self.verify(await self.issue())
        with patch.object(self.p, "put_kv_data", AsyncMock(return_value=False)):
            self.assertIn("无法确认", await self.cmd("确认绑定"))
        self.assertFalse(await bridge.linked(self.p, self.key))

    async def test_customer_proactive_and_provider_selection(self):
        await self.bind()
        c, ctx = self.p._comp, self.p.context
        self.assertEqual(c.model_origin(), qq().unified_msg_origin)
        ctx.persona_manager = SimpleNamespace(
            get_default_persona_v3=AsyncMock(return_value={"prompt": "default"}),
            resolve_selected_persona=AsyncMock(
                return_value=("chosen", {"prompt": "chosen"}, None, False)
            ),
        )
        ctx.conversation_manager = SimpleNamespace(
            get_curr_conversation_id=AsyncMock(return_value="cid51"),
            get_conversation=AsyncMock(
                return_value=SimpleNamespace(
                    persona_id="chosen",
                    history='[{"role":"user","content":[{"type":"text","text":"同一个人"}]},{"role":"tool","content":"internal"}]',
                )
            ),
        )
        provider = SimpleNamespace(
            text_chat=AsyncMock(return_value=SimpleNamespace(completion_text="ok"))
        )
        ctx.get_using_provider.return_value = provider
        await type(c).generate(c, c.model_origin(), "prompt")
        ctx.get_using_provider.assert_called_once_with(qq().unified_msg_origin)
        self.assertEqual(
            provider.text_chat.await_args.kwargs["contexts"],
            [{"role": "user", "content": "同一个人"}],
        )
        self.assertEqual(
            provider.text_chat.await_args.kwargs["system_prompt"], "chosen"
        )
        await self.switch()
        self.assertNotEqual(c.model_origin(), self.p._owner)
        self.assertNotEqual(c.model_origin(), qq().unified_msg_origin)

    async def test_customer_qq_mode_proactive_verifies_current_listener(self):
        await self.bind()
        self.n.mode = "QQ"
        self.n.key = None
        self.assertTrue(
            await self.n.proactive(self.p._owner, "你好", self.p._comp.serial, "QQ")
        )
        self.assertEqual(self.p.context.sent[0][0], qq().unified_msg_origin)
        self.p.engine.presence.return_value = {"unknown": True}
        self.assertFalse(
            await self.n.proactive(self.p._owner, "旧消息", self.p._comp.serial, "QQ")
        )
        self.assertEqual(len(self.p.context.sent), 1)

    async def test_away_customer_retains_only_own_read_tools(self):
        await self.bind()
        await self.switch()
        original = SimpleNamespace(
            tools=[
                SimpleNamespace(name=name)
                for name in (
                    "ordinary",
                    "netease_login_qr",
                    "netease_together_now",
                    "netease_get_lyric",
                    "netease_together_control",
                    "netease_listening_memory",
                )
            ]
        )
        req = SimpleNamespace(system_prompt="", func_tool=original)
        await self.p.inject_room_context(qq(), req)
        self.assertEqual(
            [t.name for t in req.func_tool.tools],
            ["ordinary", "netease_get_lyric", "netease_listening_memory"],
        )
        self.assertEqual(len(original.tools), 6)
