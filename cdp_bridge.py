"""可选：本机网易云客户端 CDP 桥（用于「建房 + 原生邀请」）。

纯 HTTP 方案（见 ``together.py``）只能作为**被邀请方**进房：
原项目文档也写明了「无法仅依赖 HTTP API 主动创建并维持可加入的一起听房间」。

如果 AstrBot 恰好跑在装了网易云桌面客户端的机器上（macOS 已验证 / Windows 需自行确认），
就能借用客户端内部 Redux action 真正建房。这里把上游 MCP 的注入脚本原样搬过来，
只是把 ``subprocess.run`` 换成 ``asyncio`` 子进程，避免阻塞事件循环。

依赖：客户端需以 ``--remote-debugging-port=9222`` 启动；Node.js ≥ 22（要全局 WebSocket）。
"""

from __future__ import annotations

import asyncio
import json
import os
import platform
import urllib.request
from typing import Any, Dict, Optional

DEFAULT_PORT = 9222
MAC_APP_PATH = "/Applications/NeteaseMusic.app"
MAC_BUNDLE_ID = "com.netease.163music"
MAC_PROCESS = "NeteaseMusic"

WINDOWS_CANDIDATES = [
    os.path.expandvars(r"%LOCALAPPDATA%\Netease\CloudMusic\cloudmusic.exe"),
    os.path.expandvars(r"%PROGRAMFILES%\Netease\CloudMusic\cloudmusic.exe"),
    os.path.expandvars(r"%PROGRAMFILES(X86)%\Netease\CloudMusic\cloudmusic.exe"),
]

TARGET_URL = "orpheus://orpheus/app.html"

CDP_EVAL_SCRIPT = r"""
const ws = new WebSocket(process.argv[1]);
const expression = process.argv[2];
const awaitPromise = process.argv[3] === "1";
let finished = false;
ws.onopen = () => ws.send(JSON.stringify({
  id: 1,
  method: "Runtime.evaluate",
  params: {expression, returnByValue: true, awaitPromise}
}));
ws.onmessage = event => {
  const message = JSON.parse(event.data);
  if (message.id !== 1) return;
  finished = true;
  if (message.result && message.result.exceptionDetails) {
    const detail = message.result.exceptionDetails;
    console.error((detail.exception && detail.exception.description) || detail.text);
    process.exitCode = 1;
  } else {
    console.log(JSON.stringify(message.result && message.result.result
      ? message.result.result.value : null));
  }
  ws.close();
};
ws.onerror = () => {
  if (finished) return;
  console.error("Could not connect to the NetEase Chromium debugger.");
  process.exitCode = 1;
};
"""

BOOTSTRAP_JS = r"""
(() => {
  if (!window.__astrbotWebpackRequire) {
    webpackJsonp.push([[-991337], {
      991337: function(module, exports, require) {
        window.__astrbotWebpackRequire = require;
      }
    }, [[991337]]]);
  }
  return Boolean(window.__astrbotWebpackRequire);
})()
"""

CREATE_ROOM_JS = r"""
(async () => {
  const req = window.__astrbotWebpackRequire;
  const core = req(11).a;
  const util = req(58).c;
  const modalApi = req(28).default;
  const originalInvite = modalApi.listenTogetherInvite;
  const previousRoomId =
    (core.getStore()["async:listenTogether"].roomInfo || {}).roomId || "";
  modalApi.listenTogetherInvite = () => Promise.resolve({inviteFriendHandle: () => {}});
  try {
    await Promise.resolve(core.getDispatch()({
      type: "async:listenTogether/startListenTogether",
      payload: {target: "renew_invite", refer: "songplay_more"}
    }));
    let roomInfo = {};
    for (let attempt = 0; attempt < 24; attempt += 1) {
      roomInfo = core.getStore()["async:listenTogether"].roomInfo || {};
      if (
        roomInfo.roomId && roomInfo.creatorId &&
        roomInfo.roomId !== previousRoomId &&
        ["waiting", "togetherOwner"].includes(util.utilStatus) &&
        util.heartbeatCounting != null
      ) break;
      await new Promise(resolve => setTimeout(resolve, 250));
    }
    if (
      !roomInfo.roomId || !roomInfo.creatorId ||
      roomInfo.roomId === previousRoomId ||
      !["waiting", "togetherOwner"].includes(util.utilStatus) ||
      util.heartbeatCounting == null
    ) {
      throw new Error("NetEase client did not finish creating an active room.");
    }
    return {
      status: util.utilStatus,
      roomId: roomInfo.roomId,
      roomInfo,
      heartbeatActive: true
    };
  } finally {
    modalApi.listenTogetherInvite = originalInvite;
  }
})()
"""

STATE_JS = r"""
(() => {
  const req = window.__astrbotWebpackRequire;
  const core = req(11).a;
  const util = req(58).c;
  let store;
  try { store = core.getStore(); }
  catch (_) { return {storeReady: false}; }
  const listenTogether = store["async:listenTogether"];
  const roomInfo = (listenTogether && listenTogether.roomInfo) || {};
  return {
    status: util.utilStatus,
    heartbeatActive: util.heartbeatCounting != null,
    storeReady: Boolean(listenTogether && listenTogether.roomInfo),
    roomInfo
  };
})()
"""

LEAVE_JS = "window.__astrbotWebpackRequire(58).c.leaveListenTogether({silent:true}); true"


class CdpError(Exception):
    pass


class CdpBridge:
    def __init__(
        self,
        port: int = DEFAULT_PORT,
        node_path: str = "node",
        client_path: str = "",
        logger: Any = None,
    ) -> None:
        self.port = int(port or DEFAULT_PORT)
        self.node_path = node_path or "node"
        self.logger = logger
        self.client_path = client_path or self._detect_client()

    # -- 环境 -------------------------------------------------------------- #
    @staticmethod
    def _detect_client() -> str:
        system = platform.system()
        if system == "Darwin":
            return MAC_APP_PATH if os.path.isdir(MAC_APP_PATH) else ""
        if system == "Windows":
            for path in WINDOWS_CANDIDATES:
                if path and os.path.isfile(path):
                    return path
        return ""

    @property
    def supported(self) -> bool:
        return bool(self.client_path)

    def _describe(self) -> str:
        return "{} (port {})".format(self.client_path or "not found", self.port)

    # -- CDP --------------------------------------------------------------- #
    def _target_sync(self) -> Optional[str]:
        try:
            with urllib.request.urlopen(
                "http://127.0.0.1:{}/json/list".format(self.port), timeout=1.5
            ) as response:
                targets = json.loads(response.read().decode("utf-8", "ignore"))
        except Exception:
            return None
        for target in targets or []:
            if target.get("type") == "page" and target.get("url") == TARGET_URL:
                return target.get("webSocketDebuggerUrl")
        return None

    async def target(self) -> Optional[str]:
        return await asyncio.get_running_loop().run_in_executor(None, self._target_sync)

    async def _run(self, args: list, timeout: float = 12.0) -> Dict[str, Any]:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError as exc:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            raise CdpError("CDP 调用超时（{}s）".format(timeout)) from exc
        if proc.returncode != 0:
            detail = (stderr or stdout or b"").decode("utf-8", "ignore").strip()
            raise CdpError(detail or "CDP 调用失败")
        text = (stdout or b"").decode("utf-8", "ignore").strip()
        try:
            return {"value": json.loads(text) if text else None}
        except ValueError:
            return {"value": text}

    async def eval_js(self, expression: str, await_promise: bool = False) -> Any:
        target = await self.target()
        if not target:
            raise CdpError("客户端调试端口不可用：" + self._describe())
        result = await self._run(
            [
                self.node_path,
                "-e",
                CDP_EVAL_SCRIPT,
                target,
                expression,
                "1" if await_promise else "0",
            ],
            timeout=20.0 if await_promise else 12.0,
        )
        return result.get("value")

    async def ensure_client(self) -> None:
        """确保客户端带调试端口在跑；必要时重启一次。"""
        if await self.target():
            return
        if not self.client_path:
            raise CdpError(
                "没找到网易云客户端。把 client_path 配成 cloudmusic.exe / .app 的路径。"
            )
        system = platform.system()
        try:
            if system == "Darwin":
                await self._run(["/usr/bin/open", "-n", "-a", self.client_path,
                                 "--args", "--remote-debugging-port={}".format(self.port)])
            else:
                proc = await asyncio.create_subprocess_exec(
                    self.client_path,
                    "--remote-debugging-port={}".format(self.port),
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await asyncio.sleep(0.1)
                _ = proc
        except CdpError:
            raise
        except Exception as exc:
            raise CdpError("启动客户端失败：" + str(exc)) from exc

        for _ in range(40):
            await asyncio.sleep(0.5)
            if await self.target():
                return
        raise CdpError("客户端没有开放调试端口，检查是否被安全软件拦截。")

    async def bootstrap(self) -> bool:
        return bool(await self.eval_js(BOOTSTRAP_JS))

    async def state(self) -> Dict[str, Any]:
        data = await self.eval_js(STATE_JS)
        return data if isinstance(data, dict) else {"storeReady": False}

    async def create_room(self) -> Dict[str, Any]:
        await self.ensure_client()
        for _ in range(20):
            if await self.bootstrap():
                break
            await asyncio.sleep(0.5)
        else:
            raise CdpError("注入客户端 webpack 失败（客户端版本可能变了）。")
        for _ in range(40):
            state = await self.state()
            if state.get("storeReady"):
                break
            await asyncio.sleep(0.25)
        result = await self.eval_js(CREATE_ROOM_JS, await_promise=True)
        if not isinstance(result, dict) or not result.get("roomId"):
            raise CdpError("客户端没有建成房间：{}".format(result))
        return result

    async def leave(self) -> bool:
        if not await self.target():
            raise CdpError("客户端调试端口不可用。")
        await self.bootstrap()
        return bool(await self.eval_js(LEAVE_JS))