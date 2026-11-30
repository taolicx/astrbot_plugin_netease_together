"""回归测试：管理员边界、房主/客人分流及房间歌单写入安全。"""
from __future__ import annotations

import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import aiohttp

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
for path in (os.path.join(HERE, "_stub"), ROOT):
    if path not in sys.path:
        sys.path.insert(0, path)

import main
import together
from together import TogetherEngine, TogetherError

_NETWORK_ATTEMPTS = 0


async def _block_http(self, method, url, *args, **kwargs):
    global _NETWORK_ATTEMPTS
    _NETWORK_ATTEMPTS += 1
    raise AssertionError("offline tests must not send HTTP requests")


aiohttp.ClientSession._request = _block_http


class FakeEvent:
    _ncm_executed = None

    @staticmethod
    def plain_result(text):
        return text

    def stop_event(self):
        self.stopped = True


def make_plugin(is_host: bool = False):
    plugin = object.__new__(main.NeteaseTogetherPlugin)
    plugin._deny_write = lambda event: None
    plugin._deny_private_read = lambda event: "账号私有数据仅管理员可查询。"
    plugin._llm_enabled = lambda: True
    plugin._room = AsyncMock(return_value="R1")
    plugin.engine = SimpleNamespace(is_host=is_host)
    return plugin


class TestAdminBoundaries(unittest.IsolatedAsyncioTestCase):
    async def test_write_admin_only_cannot_be_disabled_by_legacy_config(self):
        plugin = object.__new__(main.NeteaseTogetherPlugin)
        plugin._is_admin = lambda event: False
        plugin._c = lambda key, default=None: False

        self.assertIsNotNone(plugin._deny_write(FakeEvent()))

    async def test_room_join_and_takeover_reject_non_admin(self):
        plugin = make_plugin()
        plugin._deny_write = lambda event: "管理员权限不足。"
        plugin.engine.current_room = AsyncMock(side_effect=AssertionError("unexpected write"))
        plugin.engine.join = AsyncMock(side_effect=AssertionError("unexpected write"))

        joined = [item async for item in plugin._tg_join(FakeEvent(), "room 123")]
        taken = [item async for item in plugin._dispatch_together(FakeEvent(), "接管")]

        self.assertIn("管理员权限不足", joined[0])
        self.assertIn("管理员权限不足", taken[0])
        plugin.engine.join.assert_not_awaited()
        plugin.engine.current_room.assert_not_awaited()

    async def test_private_command_and_tool_reads_reject_non_admin(self):
        plugin = make_plugin()
        plugin.client = SimpleNamespace(
            play_history=AsyncMock(),
            private_threads=AsyncMock(),
            private_history=AsyncMock(),
            together_records=AsyncMock(),
            user_playlists=AsyncMock(),
            playlist_detail=AsyncMock(),
        )

        outcomes = [
            item async for item in plugin._dispatch_ncm(
                FakeEvent(), forced=("history", "")
            )
        ]
        self.assertIn("仅管理员", outcomes[0])
        plugin.client.play_history.assert_not_awaited()

        outcomes = [item async for item in plugin._op_dm(FakeEvent(), "")]
        self.assertIn("仅管理员", outcomes[0])
        plugin.client.private_threads.assert_not_awaited()

        outcomes = [
            item async for item in plugin._gen_tool_private_history(
                FakeEvent(), "123", 10
            )
        ]
        self.assertIn("仅管理员", outcomes[0])
        plugin.client.private_history.assert_not_awaited()

        outcomes = [item async for item in plugin._gen_tool_playlists(FakeEvent())]
        self.assertIn("仅管理员", outcomes[0])
        plugin.client.user_playlists.assert_not_awaited()


class TestGuestSongRules(unittest.IsolatedAsyncioTestCase):
    async def test_guest_natural_language_shortcut_does_not_search_new_songs(self):
        plugin = make_plugin()
        event = FakeEvent()
        event.message_str = "切到房间外歌曲"
        plugin.engine.find_in_room = AsyncMock(return_value=None)
        plugin._song_from_query = AsyncMock(side_effect=AssertionError("unexpected search"))

        outcomes = [item async for item in plugin.cmd_switch_song(event)]

        self.assertIn("客人模式只能切换房间已有歌曲", outcomes[0])
        self.assertTrue(event.stopped)
        plugin._song_from_query.assert_not_awaited()

    async def test_guest_command_does_not_search_or_add_a_missing_song(self):
        plugin = make_plugin()
        plugin.engine.find_in_room = AsyncMock(return_value=None)
        plugin._song_from_query = AsyncMock(side_effect=AssertionError("unexpected search"))

        outcomes = [item async for item in plugin._tg_play(FakeEvent(), "房间外歌曲")]

        self.assertIn("客人模式只能切换房间已有歌曲", outcomes[0])
        plugin._song_from_query.assert_not_awaited()

    async def test_guest_llm_tool_does_not_search_or_add_a_missing_song(self):
        plugin = make_plugin()
        plugin.engine.find_in_room = AsyncMock(return_value=None)
        plugin._song_from_query = AsyncMock(side_effect=AssertionError("unexpected search"))

        outcomes = [
            item
            async for item in plugin._gen_tool_together_play(FakeEvent(), "房间外歌曲")
        ]

        self.assertIn("客人模式只能切换房间已有歌曲", outcomes[0])
        plugin._song_from_query.assert_not_awaited()

    async def test_guest_queue_tool_is_rejected(self):
        plugin = make_plugin()
        plugin._resolve_song_arg = AsyncMock(side_effect=AssertionError("unexpected lookup"))

        outcomes = [
            item
            async for item in plugin._gen_tool_together_queue(
                FakeEvent(), "房间外歌曲"
            )
        ]

        self.assertIn("排队和插播由房主操作", outcomes[0])
        plugin._resolve_song_arg.assert_not_awaited()

    async def test_guest_goto_never_adds_if_song_disappears_from_room(self):
        client = SimpleNamespace(
            together_report_list=AsyncMock(),
            together_report_play=AsyncMock(),
        )
        engine = TogetherEngine(client)
        engine.snapshot = AsyncMock(
            return_value={"ids": ["111"], "songId": "111", "seq": 1}
        )

        with self.assertRaises(TogetherError):
            await engine.goto("R1", "222", allow_add=False)

        client.together_report_list.assert_not_awaited()
        client.together_report_play.assert_not_awaited()

    async def test_guest_can_select_room_song_by_id_without_song_metadata(self):
        client = SimpleNamespace(song_detail=AsyncMock(return_value=[]))
        engine = TogetherEngine(client)
        engine.snapshot = AsyncMock(return_value={"ids": ["12345"]})

        song = await engine.find_in_room("R1", "12345")

        self.assertEqual(song["id"], "12345")
        client.song_detail.assert_awaited_once_with(["12345"])

    async def test_host_llm_tool_adds_new_song_using_host_api(self):
        plugin = make_plugin(is_host=True)
        song = {"id": "333", "name": "新歌", "artists": ["歌手"], "duration": 180000}
        plugin.engine.find_in_room = AsyncMock(return_value=None)
        plugin._song_from_query = AsyncMock(return_value=(song, []))
        plugin.engine.host_set_song = AsyncMock(return_value={})
        plugin._persist_host = AsyncMock()

        with patch.object(main.render, "fmt_snapshot", return_value="房间状态"):
            outcomes = [
                item
                async for item in plugin._gen_tool_together_play(FakeEvent(), "新歌")
            ]

        self.assertIn("已切到 新歌", outcomes[0])
        plugin.engine.host_set_song.assert_awaited_once_with("333", 180000)
        plugin._persist_host.assert_awaited_once()


class TestHostPlaylistSafety(unittest.IsolatedAsyncioTestCase):
    async def test_host_does_not_replace_list_when_initial_refresh_fails(self):
        client = SimpleNamespace(
            host_sync_list=AsyncMock(),
            host_play_command=AsyncMock(),
        )
        engine = TogetherEngine(client)
        engine.restore_host({"roomId": "R1", "creatorId": "1", "songIds": ["old"]})
        engine.host_refresh_playlist = AsyncMock(side_effect=OSError("offline"))

        with self.assertRaises(TogetherError):
            await engine.host_set_song("222")

        client.host_sync_list.assert_not_awaited()
        client.host_play_command.assert_not_awaited()

    async def test_host_list_edit_fails_closed_when_initial_refresh_fails(self):
        client = SimpleNamespace(host_sync_list=AsyncMock())
        engine = TogetherEngine(client)
        engine.restore_host({"roomId": "R1", "creatorId": "1", "songIds": ["stale"]})
        engine.host_refresh_playlist = AsyncMock(side_effect=OSError("offline"))

        with self.assertRaises(TogetherError):
            await engine.host_edit_list(lambda ids: [], lambda live: not live)

        client.host_sync_list.assert_not_awaited()

    async def test_host_list_edit_reports_failed_verification(self):
        client = SimpleNamespace(host_sync_list=AsyncMock(return_value={}))
        engine = TogetherEngine(client)
        engine.restore_host({"roomId": "R1", "creatorId": "1"})
        engine.my_uid = AsyncMock(return_value="1")
        engine.host_refresh_playlist = AsyncMock(
            side_effect=[
                {"ids": ["111"], "versions": []},
                {"ids": ["111"], "versions": []},
                {"ids": ["111"], "versions": []},
                {"ids": ["111"], "versions": []},
                {"ids": ["111"], "versions": []},
                {"ids": ["111"], "versions": []},
            ]
        )

        with patch.object(together.asyncio, "sleep", new=AsyncMock()):
            with self.assertRaises(TogetherError):
                await engine.host_edit_list(lambda ids: [], lambda live: not live)

        self.assertEqual(client.host_sync_list.await_count, 3)

    async def test_host_does_not_play_unverified_song(self):
        client = SimpleNamespace(
            host_sync_list=AsyncMock(return_value={}),
            host_play_command=AsyncMock(),
        )
        engine = TogetherEngine(client)
        engine.restore_host({"roomId": "R1", "creatorId": "1", "songIds": ["111"]})
        engine.my_uid = AsyncMock(return_value="1")
        engine.host_refresh_playlist = AsyncMock(
            side_effect=[
                {"ids": ["111"], "songId": "111", "versions": []},
                {"ids": ["111"], "songId": "111", "versions": []},
                {"ids": ["111"], "songId": "111", "versions": []},
                {"ids": ["111"], "songId": "111", "versions": []},
            ]
        )

        with patch.object(together.asyncio, "sleep", new=AsyncMock()):
            with self.assertRaises(TogetherError):
                await engine.host_set_song("222")

        client.host_sync_list.assert_awaited()
        client.host_play_command.assert_not_awaited()


class TestSafetyTestsStayOffline(unittest.TestCase):
    def test_no_http_attempts_were_made(self):
        self.assertEqual(_NETWORK_ATTEMPTS, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
