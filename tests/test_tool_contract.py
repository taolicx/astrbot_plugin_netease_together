"""锁定 AstrBot 的硬约束：llm_tool 的 Args 类型只能用 string/number/object/array/boolean。

写 `integer` 或 `int` 会让 AstrBot 直接抛 ValueError，**整个插件导入失败**，
表现为「Failed to import plugin ... 不支持的参数类型：integer」。
v4.29 实测过，所以在这里钉死。
"""
from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

import aiohttp

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests" / "_stub"))

SUPPORTED = {"string", "number", "object", "array", "boolean"}
# AstrBot 会先做 PY_TO_JSON_TYPE 映射，这些 python 名都会被换成 json 名
PY_TO_JSON = {
    "str": "string", "int": "integer", "float": "number", "bool": "boolean",
    "list": "array", "dict": "object", "list[str]": "array", "list[int]": "array",
}

_NETWORK_ATTEMPTS = 0


async def _block_http(self, method, url, *args, **kwargs):
    global _NETWORK_ATTEMPTS
    _NETWORK_ATTEMPTS += 1
    raise AssertionError("offline tests must not send HTTP requests")


aiohttp.ClientSession._request = _block_http


def tool_docstrings(source: str) -> list[tuple[str, str]]:
    """抽出每个 @filter.llm_tool 后面那个函数的三引号文档。"""
    out = []
    for match in re.finditer(
        r'@filter\.llm_tool\(name="([^"]+)"\)\s*\n\s*async def \w+\([^)]*\):\s*\n\s*"""(.*?)"""',
        source,
        re.S,
    ):
        out.append((match.group(1), match.group(2)))
    return out


class TestToolDocTypes(unittest.TestCase):
    def setUp(self) -> None:
        self.src = (ROOT / "main.py").read_text(encoding="utf-8", errors="ignore")
        self.tools = tool_docstrings(self.src)

    def test_found_tools(self) -> None:
        self.assertGreaterEqual(len(self.tools), 9, "llm_tool 数量不对")

    def test_arg_types_supported(self) -> None:
        bad = []
        for name, doc in self.tools:
            in_args = False
            for line in doc.splitlines():
                stripped = line.strip()
                if stripped.startswith("Args:"):
                    in_args = True
                    continue
                if in_args and stripped and not line.startswith(" " * 4):
                    in_args = False
                if not in_args:
                    continue
                m = re.match(r"(\w+)\(([^)]+)\)", stripped)
                if not m:
                    continue
                arg_name, raw_type = m.group(1), m.group(2).strip()
                # 支持 list[string] 这种写法
                head = re.match(r"(\w+)(\[(\w+)\])?", raw_type)
                names = [head.group(1)] + ([head.group(3)] if head.group(3) else [])
                for raw in names:
                    final = PY_TO_JSON.get(raw, raw)
                    if final not in SUPPORTED:
                        bad.append("{}: {}({}) → {}".format(name, arg_name, raw_type, final))
        self.assertEqual(bad, [], "这些参数类型会让插件加载失败：\n" + "\n".join(bad))

    def test_no_integer_alias(self) -> None:
        self.assertNotIn("(integer)", self.src)
        self.assertNotIn("(int)", self.src)


class TestAdminResolution(unittest.TestCase):
    """超级管理员判定：dict 配置 / 对象配置 / 磁盘兜底 三条路都要能走通。"""

    def _plugin(self, tutorial_cfg=None):
        import main as plug

        plugin = plug.NeteaseTogetherPlugin.__new__(plug.NeteaseTogetherPlugin)

        class Ctx:
            def __init__(self, cfg):
                self._cfg = cfg

            def get_config(self, umo=None):
                return self._cfg

        plugin.context = Ctx(tutorial_cfg if tutorial_cfg is not None else {})
        plugin.cfg = {"admins": [], "write_admin_only": True}
        return plugin

    def test_dict_config(self) -> None:
        plugin = self._plugin({"admins_id": ["1556592332"]})
        self.assertEqual(plugin._astrbot_super_admins(), ["1556592332"])

    def test_object_config(self) -> None:
        import types

        plugin = self._plugin(types.SimpleNamespace(admins_id=["1556592332"]))
        self.assertEqual(plugin._astrbot_super_admins(), ["1556592332"])

    def test_manual_admins(self) -> None:
        plugin = self._plugin({})
        plugin.cfg = {"admins": "123456, 777", "write_admin_only": True}

        class Ev:
            role = ""

            def __init__(self, uid):
                self._uid = uid

            def get_sender_id(self):
                return self._uid

        self.assertTrue(plugin._is_admin(Ev("777")))
        self.assertFalse(plugin._is_admin(Ev("888")))

    def test_role_admin(self) -> None:
        plugin = self._plugin({})

        class Ev:
            def __init__(self):
                self.role = "admin"

            def get_sender_id(self):
                return "anything"

        self.assertTrue(plugin._is_admin(Ev()))


class TestToolReturnContract(unittest.TestCase):
    """工具必须是「返回字符串」的普通协程，不能是 async generator。

    实测 v4.29 `tool_loop_agent_runner.py:1472`：工具只 yield 不 return 时
    resp 为 None，框架判定「已自行发给用户」并直接结束整轮 Agent Loop，
    模型拿不到任何数据。所以这里钉死：不是 asyncgenfunction。
    """

    def setUp(self) -> None:
        sys.path.insert(0, str(ROOT / "tests" / "_stub"))
        import main as plug

        self.plug = plug

    def test_not_async_generators(self) -> None:
        import inspect

        bad = []
        for name in dir(self.plug.NeteaseTogetherPlugin):
            if not name.startswith("tool_"):
                continue
            fn = getattr(self.plug.NeteaseTogetherPlugin, name)
            if inspect.isasyncgenfunction(fn):
                bad.append(name)
        self.assertEqual(bad, [], "这些工具还在 yield，LLM 会拿不到结果：{}".format(bad))

    def test_now_returns_text(self) -> None:
        """工具返回字符串，且不依赖网络（snapshot 打桩）。"""
        import asyncio
        import types

        from astrbot.api import AstrBotConfig
        from astrbot.api.event import AstrMessageEvent
        from astrbot.api.star import Context

        plugin = self.plug.NeteaseTogetherPlugin(
            Context(), AstrBotConfig({"cookie": "MUSIC_U=stub", "default_room_id": "R1"})
        )

        fake = {
            "roomId": "R1",
            "songId": "111",
            "song": {"name": "测试曲", "artists": ["某人"], "duration": 200000},
            "elapsed": 42.0,
            "duration": 200.0,
            "playStatus": "PLAY",
            "ids": ["111"],
            "index": 0,
            "together": True,
            "partner": {"userId": "9", "nickname": "陪听的人"},
        }

        async def snap(room_id):
            return dict(fake)

        async def room(explicit=""):
            return "R1"

        async def presence(snapshot):
            return {}

        plugin.engine.snapshot = snap
        plugin.engine.presence = presence
        plugin._room = room
        event = AstrMessageEvent("/一起听", sender_id="1", role="admin")
        loop = asyncio.new_event_loop()
        try:
            out = loop.run_until_complete(plugin.tool_together_now(event))
        finally:
            loop.close()
        self.assertIsInstance(out, str)
        self.assertIn("测试曲", out)
        self.assertIn("0:42", out)


class TestZZOfflineNetwork(unittest.TestCase):
    def test_contract_tests_did_not_attempt_http(self) -> None:
        self.assertEqual(_NETWORK_ATTEMPTS, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
