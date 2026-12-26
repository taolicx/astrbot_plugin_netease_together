"""用已安装的 AstrBot 4.29.4 验证原生事件、共享人设、工具与后台会话。

运行 python tests/astrbot_4294_smoke.py。独立进程和临时目录，不使用现有 AstrBot
数据。模型仅监听回环地址，云信、网易云和 QQ 会话数据均为模拟数据。
"""

import asyncio
import importlib
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiohttp import web


def prepare():
    dist = Path.cwd() / "data" / "plugins" / "astrbot_plugin_netease_together"
    dist.mkdir(parents=True)
    repo = Path(__file__).resolve().parents[1]
    for f in [
        *repo.glob("*.py"),
        repo / "metadata.yaml",
        repo / "requirements.txt",
        repo / "_conf_schema.json",
    ]:
        shutil.copyfile(f, dist / f.name)
    shutil.copytree(
        repo / "native_chat",
        dist / "native_chat",
        ignore=shutil.ignore_patterns("node_modules", "runtime"),
    )
    sys.path.insert(0, str(Path.cwd()))
    importlib.invalidate_caches()


calls = []


async def chat(request):
    data = await request.json()
    calls.append(data)
    messages = data["messages"]
    tools = [it["function"]["name"] for it in data.get("tools", [])]
    print(
        "QA MODEL",
        len(calls),
        len(messages),
        "stream",
        data.get("stream"),
        "control",
        "netease_together_control" in tools,
        "login",
        "netease_login_qr" in tools,
        "context",
        "当前在网易云" in str(messages),
        flush=True,
    )
    last = str(messages[-1])
    lyric = "现在唱到哪句了" in last
    name = "netease_together_current_lyric" if lyric else "netease_together_control"
    args = {} if lyric else {"command": "next"}
    tool = (lyric or "换个曲子听听" in last) and messages[-1]["role"] == "user"
    if tool:
        assert name in tools
    msg = {"role": "assistant", "content": "模拟人设回复"}
    if tool:
        msg.update(
            content=None,
            tool_calls=[
                dict(
                    id=f"call_test_{len(calls)}",
                    type="function",
                    function=dict(name=name, arguments=json.dumps(args)),
                )
            ],
        )
    return web.json_response(
        dict(
            id="chatcmpl-demo",
            object="chat.completion",
            created=int(time.time()),
            model="gpt-4o-mini",
            choices=[
                dict(
                    index=0, message=msg, finish_reason="tool_calls" if tool else "stop"
                )
            ],
            usage=dict(prompt_tokens=20, completion_tokens=5, total_tokens=25),
        )
    )


async def check_customers(core, plugin, room):
    """真实调度 QQ→网易云→QQ 和换人后的模型请求，外部平台仅用本地替身。"""
    import re
    from astrbot.api.event import AstrMessageEvent
    from astrbot.api.message_components import Plain
    from astrbot.api.platform import AstrBotMessage, MessageMember, MessageType, PlatformMetadata

    ctx, n = plugin.context, plugin._native
    b = sys.modules[type(n).__module__].bridge
    scheduler = next(iter(core.pipeline_scheduler_mapping.values()))
    replies = []
    plugin.cfg["admins"] = ["42"]

    class FakeQQ(AstrMessageEvent):
        async def send(self, chain):
            replies.append("".join(getattr(seg, "text", "") for seg in chain.chain))
            self._has_send_oper = True

    async def qq(who, body):
        msg = AstrBotMessage()
        msg.type, msg.self_id = MessageType.FRIEND_MESSAGE, "999"
        msg.sender = MessageMember(user_id=who, nickname="listener")
        msg.session_id, msg.message_id = who, str(time.time_ns())
        msg.message_str, msg.message = body, [Plain(body)]
        msg.raw_message, msg.timestamp = {}, int(time.time())
        meta = PlatformMetadata(name="aiocqhttp", description="QQ", id="qq")
        ev = FakeQQ(body, msg, meta, who)
        ev.is_at_or_wake_command = True
        prev = len(replies)
        await asyncio.wait_for(scheduler.execute(ev), 20)
        assert len(replies) > prev, "QQ no response"
        return replies[-1]

    async def join(who, peer):
        room["partner"] = {"userId": peer}
        room["users"][1] = room["partner"]
        await plugin._comp.switch_listener(peer)
        n.key = n._session(room)
        n.link = SimpleNamespace(send=AsyncMock(return_value=True), stopped=asyncio.Event())
        n.ready.set()
        old_calls = len(calls)
        answer = await qq(who, "/一起听 绑定")
        match = re.search(r"绑定 ([0-9]{8})", answer)
        assert match, "challenge missing"
        await b.dispatch(n, n.key, n.link, match[0])
        assert "已绑定" in await qq(who, "/一起听 确认绑定")
        assert len(calls) == old_calls, "binding must not invoke the model"
        assert await b.route(plugin, n.key) == f"qq:FriendMessage:{who}"

    await ctx.persona_manager.create_persona(
        "customerA", "PERSONA_CUSTOMER_A",
        tools=["netease_together_control", "netease_together_current_lyric", "netease_login_qr"],
    )
    await ctx.conversation_manager.new_conversation("qq:FriendMessage:61", "qq", persona_id="customerA")
    await join("61", "601")
    await qq("61", "记住 QQ_MARKER_A")
    assert "PERSONA_CUSTOMER_A" in str(calls[-1])
    before = len(replies)
    await b.dispatch(n, n.key, n.link, "接着说 NCM_MARKER_A")
    assert len(replies) == before and n.link.send.await_count == 2
    assert all(t in str(calls[-1]) for t in ("QQ_MARKER_A", "NCM_MARKER_A", "PERSONA_CUSTOMER_A"))
    assert "QQ_PRIVATE_CONTEXT_260" not in str(calls[-1])
    assert "netease_login_qr" not in str(calls[-1])
    steps = plugin.engine.host_step.await_count
    await qq("61", "换个曲子听听")
    assert "NCM_MARKER_A" in str(calls[-1])
    assert plugin.engine.host_step.await_count == steps + 1
    assert n.link.send.await_count == 2
    await join("62", "602")
    await b.dispatch(n, n.key, n.link, "NCM_MARKER_B")
    assert "NCM_MARKER_B" in str(calls[-1])
    assert all(t not in str(calls[-1]) for t in ("QQ_MARKER_A", "NCM_MARKER_A", "PERSONA_CUSTOMER_A", "QQ_PRIVATE_CONTEXT_260"))
    await qq("61", "刚才聊了什么")
    assert "NCM_MARKER_A" in str(calls[-1]) and "NCM_MARKER_B" not in str(calls[-1])
    offered = {t["function"]["name"] for t in calls[-1].get("tools", [])}
    assert {"netease_login_qr", "netease_together_control"}.isdisjoint(offered)
    assert "netease_together_control" in str(calls[-1]["messages"])  # 保留本人之前的工具回执
    print("QA CROSS CHANNEL QQ-NCM-QQ, TOOL, TWO CUSTOMERS PASS", flush=True)


async def check_phone_invite(core, plugin):
    """真实消息调度，QQ 发送、短链和网易云读写均模拟。"""
    from astrbot.api.event import AstrMessageEvent
    from astrbot.api.message_components import Plain
    from astrbot.api.platform import AstrBotMessage, MessageMember, MessageType, PlatformMetadata
    from unittest.mock import patch

    text = "我的耳机分你一半，和我一起听歌吧～快点开看看 https://163cn.tv/QA_test (@网易云音乐)"
    target = "https://st.music.163.com/listen-together/share/index.html?songId=1&roomId=room_test&inviterId=200"
    plugin.cfg["admins"] = ["42"]
    plugin.engine._host = None
    await plugin._forget_room()
    replies = []

    class FakeQQ(AstrMessageEvent):
        async def send(self, chain):
            replies.append("".join(getattr(seg, "text", "") for seg in chain.chain))
            self._has_send_oper = True

    scheduler = next(iter(core.pipeline_scheduler_mapping.values()))
    active = {"inRoom": True, "roomInfo": {"roomId": "room_test", "creatorId": "200"}}
    plugin.client.together_status = AsyncMock(side_effect=[{"inRoom": False}, active, active])
    plugin.client.together_accept = AsyncMock(return_value={"code": 200})
    plugin.engine.snapshot = AsyncMock(return_value={})
    invite = sys.modules[type(plugin).__module__].ncm_invite
    old_calls = len(calls)
    with patch.object(invite, "_redirect", AsyncMock(side_effect=[target, target, ""])):
        for idx, body in enumerate([text, "/一起听 加入 " + text, text]):
            msg = AstrBotMessage()
            msg.type, msg.self_id = MessageType.FRIEND_MESSAGE, "999"
            msg.sender = MessageMember(user_id="42", nickname="tester")
            msg.session_id, msg.message_id = "42", str(101 + idx)
            msg.message_str, msg.message = body, [Plain(body)]
            msg.raw_message, msg.timestamp = {}, int(time.time())
            meta = PlatformMetadata(name="aiocqhttp", description="QQ case", id="qq")
            ev = FakeQQ(body, msg, meta, "42")
            await asyncio.wait_for(scheduler.execute(ev), 12)
            print("QA INVITE", idx, ev.is_stopped(), len(replies), len(calls) - old_calls,
                  plugin.client.together_accept.await_count, flush=True)
            assert ev.is_stopped() and len(replies) == idx + 1
            assert ("网易云已确认" if idx < 2 else "未能识别") in replies[-1]
            assert len(calls) == old_calls
    plugin.client.together_accept.assert_awaited_once_with("room_test", "200")
    print("QA INVITE PASS", flush=True)

    # 从先前会话迁到 QQ 官方私聊，模拟已在房间但服务器没有返回完整歌单。
    plugin.client.together_status = AsyncMock(return_value={
        "inRoom": True, "roomInfo": {"roomId": "host_old", "creatorId": "100"}
    })
    plugin.engine._uid = "100"
    plugin.engine.snapshot = AsyncMock(return_value={
        "roomId": "host_old", "ids": [], "queueComplete": False
    })
    plugin.client.host_heartbeat = AsyncMock(return_value={"code": 200})
    plugin.client.host_room_create = AsyncMock(side_effect=AssertionError("duplicate create"))
    plugin.client.host_sync_list = AsyncMock(side_effect=AssertionError("unexpected write"))
    plugin._send_card = AsyncMock(return_value=True)
    previous = plugin._owner
    for idx, command in enumerate(["接管", "建房"]):
        body = "/一起听 " + command
        msg = AstrBotMessage()
        msg.type, msg.self_id = MessageType.FRIEND_MESSAGE, "999"
        msg.sender = MessageMember(user_id="42", nickname="tester")
        msg.session_id, msg.message_id = "42", str(201 + idx)
        msg.message_str, msg.message = body, [Plain(body)]
        msg.raw_message, msg.timestamp = {}, int(time.time())
        meta = PlatformMetadata(name="qq_official", description="C2C", id="ces")
        ev = FakeQQ(body, msg, meta, "42")
        await asyncio.wait_for(scheduler.execute(ev), 12)
        assert len(replies) == idx + 4 and "已接管" in replies[-1]
        assert previous != plugin._owner == ev.unified_msg_origin
        assert len(calls) == old_calls and plugin.engine.is_host
    for _ in range(50):
        if plugin.engine._last_beat:
            break
        await asyncio.sleep(0.01)
    assert plugin.engine._last_beat and plugin.engine._beat_session == 1
    plugin.client.host_sync_list.assert_not_awaited()
    plugin.client.host_room_create.assert_not_awaited()
    await plugin.engine.stop_host_loop()
    print("QA TAKEOVER PASS", flush=True)
    link = plugin.engine.host_links()["official"]
    assert replies[-1].splitlines()[-1] == link and replies[-1].count("https://") == 1
    plugin._send_card.assert_not_called()
    assert await invite.resolve_invite(link) == ("host_old", "100")
    feedback = await plugin.tool_together_create(ev)
    assert len(replies) == 6 and replies[-1] == link and "https://" not in feedback
    plugin._send_card.assert_not_called()
    assert plugin._owner == ev.unified_msg_origin
    assert "/share/index.html?songId=&roomId=" in link
    plugin.client.eapi = AsyncMock(return_value={
        "code": 200, "data": {"inRoom": True, "roomInfo": {
            "roomId": "host_old", "creatorId": "100", "roomUsers": [{"userId": "100"}, {"userId":"201"}]}}})
    assert link in await plugin._begin_probe(ev)
    await asyncio.sleep(0.1)
    assert "检测到听友" in plugin._probe_report(ev)
    await plugin._cancel("_probe_task")
    print("QA DIRECT LINK AND PROBE PASS", flush=True)


async def main():
    app = web.Application()
    app.router.add_post("/v1/chat/completions", chat)
    runner = web.AppRunner(app)
    await runner.setup()
    server = web.TCPSite(runner, "127.0.0.1", 0)
    await server.start()
    port = server._server.sockets[0].getsockname()[1]
    from astrbot.core import LogBroker, astrbot_config, db_helper
    from astrbot.core.core_lifecycle import AstrBotCoreLifecycle

    astrbot_config["provider"] = [
        dict(
            id="qa",
            provider="openai",
            type="openai_chat_completion",
            provider_type="chat_completion",
            enable=True,
            key=["simulated"],
            api_base=f"http://127.0.0.1:{port}/v1",
            model="gpt-4o-mini",
            timeout=8,
            proxy="",
            custom_headers={},
            modalities=["text", "tool_use"],
        )
    ]
    astrbot_config["provider_settings"]["default_provider_id"] = "qa"
    astrbot_config["provider_settings"]["streaming_response"] = False
    astrbot_config["dashboard"]["username"] = "localqa"
    astrbot_config.save_config()
    core = AstrBotCoreLifecycle(LogBroker(), db_helper)
    await core.initialize()
    task = asyncio.create_task(core.event_bus.dispatch())
    try:
        ctx = core.star_context
        p = ctx.get_registered_star("astrbot_plugin_netease_together").star_cls
        print(
            "QA PLUGIN",
            bool(p),
            bool(ctx.get_using_provider("qq:FriendMessage:42")),
            flush=True,
        )
        await p._cancel("_watch_task")
        n = p._native
        mod = sys.modules[type(n).__module__]
        b = mod.bridge
        n.mode = "网易云"
        p._room_id = "roomdemo"
        p._owner = "qq:FriendMessage:42"
        p.engine._uid = "100"
        p.client.set_cookie("MUSIC_U=stub")
        p._comp.peer = "202"
        room = dict(
            roomId=p._room_id,
            chatRoomId="123456",
            users=[{"userId": "100"}, {"userId": "202"}],
            partner={"userId": "202"},
        )
        p.engine._host = dict(roomId=p._room_id, creatorId="100", createdAt=1)
        p.engine.presence = AsyncMock(return_value=room)
        snap = dict(
            roomId=p._room_id,
            songId="1",
            song=dict(name="春天"),
            playStatus="PLAY",
            elapsed=12.5,
            duration=90,
        )
        p.engine.snapshot = AsyncMock(return_value=snap)
        p.client.lyric = AsyncMock(
            return_value={
                "lyric": "[00:01]PREVIOUS_STUB\n[00:12]CURRENT_STUB\n[00:16]FUTURE_STUB"
            }
        )
        p.engine.host_step = AsyncMock(return_value=snap)
        n.ready.set()
        key = n.key = n._session(room)
        link = n.link = SimpleNamespace(
            send=AsyncMock(return_value=True), stopped=asyncio.Event()
        )
        print("QA READY", n.valid(key, link), flush=True)

        async def send(text):
            before = link.send.await_count
            await asyncio.wait_for(b.dispatch(n, key, link, text), 20)
            print(
                "QA STEP",
                text,
                "new",
                link.send.await_count - before,
                "model calls",
                len(calls),
                "sent",
                n.sent,
                "next",
                p.engine.host_step.await_count,
                "history_err",
                n.archive_error,
                flush=True,
            )

        await send("状态")
        await send("独立对话测试")
        await ctx.persona_manager.create_persona(
            "qqpersona",
            "PERSONA_TEST_260_我是QQ人设",
            tools=[
                "netease_together_control",
                "netease_together_current_lyric",
                "netease_login_qr",
            ],
        )
        await ctx.conversation_manager.new_conversation(
            p._owner,
            "qq",
            content=[
                dict(role="user", content="QQ_PRIVATE_CONTEXT_260"),
                dict(role="assistant", content="上一个回答"),
            ],
            persona_id="qqpersona",
        )
        await b.bind_peer(n, p._owner, "绑定 202")
        await send("我刚才说过海棠")
        await send("切换下一首吧")
        await send("换个曲子听听")
        await send("现在唱到哪句了")
        last = calls[-1]["messages"][-1]
        assert last["role"] == "tool" and "CURRENT_STUB" in str(last)
        print("QA LYRIC TOOL PASS", flush=True)
        conv = ctx.conversation_manager
        cid = await conv.get_curr_conversation_id(p._owner)
        hs = await conv.get_conversation(p._owner, cid) if cid else None
        hs = json.loads(hs.history) if isinstance(hs.history, str) else hs.history
        print(
            "QA PERSONA",
            "PERSONA_TEST_260" in str(calls[1]),
            "QQ_PRIVATE_CONTEXT_260" in str(calls[1]),
            "isolation",
            "PERSONA_TEST_260" not in str(calls[0]),
            flush=True,
        )
        print(
            "QA SHARED",
            bool(hs),
            "memory",
            "海棠" in str(hs),
            "isolated",
            "独立对话测试" not in str(hs),
            flush=True,
        )
        from astrbot.dashboard.services.chat_service import ChatService

        dash = ChatService(db_helper, core)
        sessions = await dash.get_sessions("localqa", "webchat")
        history = await dash.get_session("localqa", sessions[0]["session_id"])
        counts = [len(history["history"])]
        assert "QQ_PRIVATE_CONTEXT_260" not in str(history) and "切换下一首吧" in str(
            history
        )
        print(
            "QA WebUI mirror",
            sessions[0]["display_name"].startswith("网易云一起听"),
            "切换下一首吧" in str(history),
            "QQ_PRIVATE_CONTEXT_260" not in str(history),
            flush=True,
        )
        assert (
            "PERSONA_TEST_260" in str(calls[1])
            and "QQ_PRIVATE_CONTEXT_260" in str(calls[1])
            and "PERSONA_TEST_260" not in str(calls[0])
        )
        print("QA ARCHIVE", counts, flush=True)
        assert p.engine.host_step.await_count == 2 and n.sent == 6 and counts == [12]
        assert hs and "海棠" in str(hs) and "独立对话测试" not in str(hs)
        assert "当前在网易云" in str(calls) and "netease_login_qr" not in str(calls)
        assert all("CURRENT_STUB" in str(c["messages"]) for c in calls)
        assert "FUTURE_STUB" not in str(calls) and "PREVIOUS_STUB" not in str(calls)
        p.client.lyric.assert_awaited_once_with("1")
        print(
            "QA CURRENT_LINE",
            len(calls),
            "models, one timeline, no previous or future leak",
            flush=True,
        )
        await check_customers(core, p, room)
        await check_phone_invite(core, p)
        print("QA PASS", flush=True)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await core.stop()
        await runner.cleanup()


if __name__ == "__main__":
    if sys.argv[1:] == ["--isolated"]:
        if os.environ.get("NCM_SMOKE_ROOT") != str(Path.cwd()) or any(
            Path.cwd().iterdir()
        ):
            raise RuntimeError("只允许从独立空目录运行子进程。")
        prepare()
        asyncio.run(main())
    else:
        with tempfile.TemporaryDirectory(prefix="ncm-astrbot-") as td:
            env = dict(os.environ)
            for name in (
                "NETEASE_COOKIE",
                "ASTRBOT_RESET_DASHBOARD_PASSWORD",
                "ASTRBOT_RELOAD",
            ):
                env.pop(name, None)
            env.update(
                ASTRBOT_ROOT=td,
                NCM_SMOKE_ROOT=td,
                ASTRBOT_DASHBOARD_INITIAL_PASSWORD="Qa9!" + secrets.token_hex(8),
                DASHBOARD_HOST="127.0.0.1",
            )
            subprocess.run(
                [sys.executable, "-B", str(Path(__file__).resolve()), "--isolated"],
                cwd=td,
                env=env,
                check=True,
                timeout=240,
            )
