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
