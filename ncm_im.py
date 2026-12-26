"""房间文字协议和独立云信进程。仅通过匿名管道交换临时凭据。"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from uuid import uuid4

BASE = Path(__file__).resolve().parent / "native_chat"


class ChatError(Exception):
    """只携带可以显示给管理员的简短原因。"""


def node_path(configured=""):
    local = BASE / "runtime" / ("node.exe" if os.name == "nt" else "node")
    return shutil.which(str(configured or (local if local.is_file() else "node")))


def environment(configured=""):
    if not node_path(configured):
        return "缺少 Node.js 22"
    if not (BASE / "node_modules/node-nim/build/Release/node-nim.node").is_file():
        return "未安装云信 SDK"
    return ""


def self_check(configured=""):
    """在临时进程中初始化 SDK，无账号、无登录、无消息。"""
    missing = environment(configured)
    if missing:
        return missing
    try:
        result = subprocess.run(
            [node_path(configured), str(BASE / "sidecar.mjs"), "--check"],
            capture_output=True,
            timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if result.returncode == 0 and b'"sdk_ok"' in result.stdout:
            return "云信 SDK 离线初始化通过"
        if b'"node_version"' in result.stdout:
            return "需要 Node.js 22.16 至 22.x"
    except (OSError, subprocess.TimeoutExpired):
        pass
    return "云信 SDK 离线初始化失败，请检查依赖和系统架构"


def obj(value):
    if isinstance(value, str) and value.startswith("{"):
        try:
            value = json.loads(value)
        except (ValueError, RecursionError):
            return {}
    return value if isinstance(value, dict) else {}


def receive(raw, room, peer, own, since_ms):
    """只接受当前双人房间、来自对端的普通文字。拒绝回放和自己的回声。"""
    raw = obj(raw)
    if str(raw.get("msg_type_")) != "0":
        return
    sender = str(raw.get("from_id_") or "")
    ext = obj(obj(raw.get("msg_setting_")).get("ext_"))
    client = obj(ext.get("clientExt"))
    sender_uid = str(obj(ext.get("serverExt")).get("userId") or "")
    if not sender or sender in own or sender_uid in own:
        return
    if (sender_uid or sender) != peer or (sender.isdecimal() and sender != peer):
        return
    if (
        str(client.get("roomId") or room) != room
        or client.get("bizType", "listenTogether") != "listenTogether"
    ):
        return
    mid = str(raw.get("client_msg_id_") or client.get("clientMsgId") or "")
    try:
        stamp = int(raw.get("timetag_") or 0)
    except (ValueError, TypeError, OverflowError):
        return
    if not mid or len(mid) > 160 or stamp < since_ms:
        return
    for field in ("msg_body_", "msg_attach_"):
        value = raw.get(field)
        if isinstance(value, str) and value.strip().startswith("{"):
            data = obj(value.strip())
            value = next(
                (
                    data.get(k)
                    for k in ("text", "content", "body", "msg")
                    if isinstance(data.get(k), str)
                ),
                "",
            )
        if isinstance(value, str) and 0 < len(value.strip()) <= 500:
            return mid, value.strip()


def message(room, text, profile):
    """网易云一起听文字气泡格式，房间 ID 和云信聊天室 ID 不能混用。"""
    text = text.strip()
    if not text or len(text) > 500:
        raise ChatError("文字应为 1 至 500 字")
    mid = str(uuid4())
    ext = {
        "appName": "music",
        "clientExt": {
            "bizType": "listenTogether",
            "ltType": "FRIEND",
            "roomId": room,
            "clientMsgId": mid,
        },
    }
    if profile.get("nickname") and profile.get("avatar"):
        ext["serverExt"] = {
            "userId": int(profile["userId"]),
            "nickname": profile["nickname"],
            "avatarUrl": profile["avatar"],
            "msgId": 10**10 + int(mid[:8], 16),
        }
    return {
        "msg_type_": 0,
        "sub_type_": 0,
        "msg_attach_": text,
        "msg_body_": "",
        "client_msg_id_": mid,
        "msg_setting_": {
            "ext_": json.dumps(ext, ensure_ascii=False, separators=(",", ":")),
            "history_save_": True,
            "route_enabled_": True,
            "anti_spam_using_yidun_": 1,
        },
    }


class Bridge:
    """每个连接一个子进程。Windows Selector 和 Proactor 循环都可用。"""

    def __init__(self, node, on_message):
        self.node, self.on_message = node, on_message
        self.proc = self.reader = self.tmp = None
        self.stopped = asyncio.Event()
        self.waiting = {}
        self.lock = asyncio.Lock()

    def _start(self):
        # 不继承 AstrBot 的模型密钥、Cookie、NODE_OPTIONS 等。
        allowed = {
            "PATH",
            "SYSTEMROOT",
            "WINDIR",
            "HOME",
            "USERPROFILE",
            "SYSTEMDRIVE",
            "APPDATA",
            "LOCALAPPDATA",
            "LANG",
            "LC_ALL",
            "COMSPEC",
            "PATHEXT",
        }
        env = {k: v for k, v in os.environ.items() if k.upper() in allowed}
        self.tmp = tempfile.TemporaryDirectory(
            prefix="astrbot-nim-", ignore_cleanup_errors=True
        )
        env.update(TEMP=self.tmp.name, TMP=self.tmp.name, TMPDIR=self.tmp.name)
        self.proc = subprocess.Popen(
            [self.node, str(BASE / "sidecar.mjs")],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            cwd=self.tmp.name,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            env=env,
        )

    async def _read(self):
        try:
            while True:
                line = await asyncio.to_thread(self.proc.stdout.readline, 131073)
                if not line or len(line) > 131072:
                    break
                event = obj(line.decode("utf-8", "replace").strip())
                kind = event.get("ev")
                if kind == "message":
                    self.on_message(event.get("msg"))
                elif kind == "exit" or (kind == "link" and event.get("condition") == 2):
                    break
                elif kind in ("ready", "fatal", "sent", "connected", "error"):
                    rid = event.get("rid") or "init"
                    pending = self.waiting.get(rid)
                    if pending and not pending.done():
                        pending.set_result(event)
                    if kind == "fatal":
                        break
        finally:
            self.stopped.set()
            for pending in self.waiting.values():
                if not pending.done():
                    pending.set_result({})

    async def _request(self, action, timeout, **fields):
        if self.stopped.is_set():
            raise ChatError("聊天室已断开")
        rid = uuid4().hex
        pending = self.waiting[rid] = asyncio.get_running_loop().create_future()
        data = json.dumps(dict(op=action, rid=rid, **fields), ensure_ascii=False) + "\n"
        try:
            async with self.lock:
                await asyncio.to_thread(self._write, data.encode())
            return await asyncio.wait_for(pending, timeout)
        finally:
            self.waiting.pop(rid, None)

    def _write(self, data):
        self.proc.stdin.write(data)
        self.proc.stdin.flush()

    async def connect(self, chat, credentials, profile):
        self._start()
        ready = self.waiting["init"] = asyncio.get_running_loop().create_future()
        self.reader = asyncio.create_task(self._read())
        hello = await asyncio.wait_for(ready, 12)
        if hello.get("ev") != "ready":
            if hello.get("reason") == "node_version":
                raise ChatError("需要 Node.js 22.16 至 22.x")
            raise ChatError("云信 SDK 加载失败，请重新运行安装检查")
        result = await self._request(
            "connect",
            45,
            chatRoomId=chat,
            **credentials,
            profile={
                "nick": profile.get("nickname", ""),
                "avatar": profile.get("avatar", ""),
            },
        )
        if result.get("ev") != "connected":
            code = result.get("code")
            detail = f"（{code}）" if isinstance(code, int) and code else ""
            raise ChatError("云信进房失败" + detail)

    async def send(self, msg):
        ack = await self._request("send", 12, msg=msg)
        return (
            ack.get("ev") == "sent"
            and ack.get("code") == 200
            and ack.get("id") == msg["client_msg_id_"]
        )

    def _terminate(self):
        if not self.proc:
            return
        if self.proc.poll() is None:
            try:
                self.proc.stdin.close()
                self.proc.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired):
                self.proc.kill()
                self.proc.wait(timeout=3)

    async def close(self):
        self.stopped.set()
        try:
            await asyncio.to_thread(self._terminate)
            if self.reader:
                await asyncio.gather(self.reader, return_exceptions=True)
            if self.proc:
                self.proc.stdout.close()
                self.proc.stdin.close()
        finally:
            if self.tmp:
                await asyncio.to_thread(self.tmp.cleanup)
