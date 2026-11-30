"""离线自测：加密、排序、播放状态机。不需要登录、不碰网络。

    python -m unittest discover -s tests -v
"""
import os
import sys
import time
import unittest

import aiohttp

HERE = os.path.dirname(os.path.abspath(__file__))
for path in (os.path.join(HERE, "_stub"), os.path.dirname(HERE)):
    if path not in sys.path:
        sys.path.insert(0, path)

import eapi  # noqa: E402
import ncm_client as nc  # noqa: E402
from together import TogetherEngine  # noqa: E402

_NETWORK_ATTEMPTS = 0


async def _block_network(self, method, url, *args, **kwargs):
    global _NETWORK_ATTEMPTS
    _NETWORK_ATTEMPTS += 1
    raise AssertionError("offline tests must not send HTTP requests")


aiohttp.ClientSession._request = _block_network


class TestCrypto(unittest.TestCase):
    def test_aes_fips197(self):
        # FIPS-197 附录 C.1 官方向量：验证纯标准库 AES-128 没写错
        key = bytes.fromhex("000102030405060708090a0b0c0d0e0f")
        plain = bytes.fromhex("00112233445566778899aabbccddeeff")
        block = eapi._encrypt_block(plain, eapi._expand_key(key))  # noqa: SLF001
        self.assertEqual(block.hex(), "69c4e0d86a7b0430d8cdb78070b4c55a")

    def test_encrypt_decrypt_roundtrip(self):
        key = eapi.EAPI_KEY
        plain = b'{"hello": "world"}'
        blob = eapi.aes128_ecb_encrypt(plain, key)
        self.assertEqual(eapi.aes128_ecb_decrypt(blob, key), plain)

    def test_params_hex(self):
        params = eapi.build_params("/api/room/create", {"a": 1})
        self.assertTrue(params)
        self.assertTrue(all(c in "0123456789ABCDEF" for c in params))


class TestRanking(unittest.TestCase):
    COVERS = [
        {"id": "1", "name": "晴天 (原唱 周杰伦)", "artists": ["RyaVocal"]},
        {"id": "2", "name": "晴天 钢琴版", "artists": ["NoName"]},
    ]
    ORIGINAL = {"id": "186016", "name": "晴天", "artists": ["周杰伦"], "fee": 1}

    def test_cover_detected(self):
        for song in self.COVERS:
            self.assertTrue(nc.is_probable_cover(song), song["name"])
        self.assertFalse(nc.is_probable_cover(self.ORIGINAL))

    def test_original_first(self):
        ranked = nc.rank_songs(self.COVERS + [self.ORIGINAL], "晴天", "周杰伦")
        self.assertEqual(ranked[0]["id"], "186016")

    def test_no_silent_cover(self):
        song, _ = nc.pick_song(nc.rank_songs(self.COVERS, "晴天", "周杰伦"), "晴天", "周杰伦")
        self.assertIsNone(song)


class StubClient(nc.NcmClient):
    def __init__(self):
        super().__init__(cookie="MUSIC_U=fake; __csrf=abc")
        self.play = {}

    async def host_room_snapshot(self, room_id):
        return {
            "playCommand": dict(self.play),
            "playlist": {"displayList": {"result": ["111", "222"]}},
        }

    async def song_info(self, song_id):
        return {"id": song_id, "name": "歌" + str(song_id), "artists": ["A"], "duration": 200000}

    async def user_nickname(self, user_id):
        return "搭子"


class TestPlayState(unittest.IsolatedAsyncioTestCase):
    async def test_pause_freezes_progress(self):
        client = StubClient()
        engine = TogetherEngine(client)
        engine.restore_host({"roomId": "R1", "creatorId": "1"})
        client.play = {
            "userId": 2, "commandType": "PAUSE", "playStatus": "PAUSE",
            "progress": 39725, "targetSongId": "111", "clientSeq": 6,
            "serverSeq": int(time.time() * 1000),
        }
        snap = await engine._normalize("R1", await client.host_room_snapshot("R1"), host=True)
        self.assertEqual(snap["playStatus"], "PAUSE")
        self.assertAlmostEqual(snap["elapsed"], 39.7, places=1)
        self.assertEqual(snap["lastCommandBy"], "2")

    async def test_new_command_adopted(self):
        client = StubClient()
        engine = TogetherEngine(client)
        engine.restore_host({"roomId": "R1", "creatorId": "1"})
        client.play = {
            "userId": 2, "commandType": "PLAY", "playStatus": "PLAY",
            "progress": 100000, "targetSongId": "111", "clientSeq": 7,
            "serverSeq": int(time.time() * 1000),
        }
        snap = await engine._normalize("R1", await client.host_room_snapshot("R1"), host=True)
        self.assertEqual(snap["playStatus"], "PLAY")
        self.assertAlmostEqual(snap["elapsed"], 100.0, delta=1.5)

    async def test_no_auto_advance_by_default(self):
        client = StubClient()
        engine = TogetherEngine(client)
        engine.restore_host({"roomId": "R1", "creatorId": "1"})
        engine._clock["R1"] = {
            "seq": 1, "song": "111", "base": 999.0, "ts": time.time() - 1, "status": "PLAY",
        }
        engine._host["durationMs"] = 1000
        self.assertFalse(await engine.host_maybe_advance())


class TestOfflineNetwork(unittest.TestCase):
    def test_suite_did_not_attempt_http(self):
        self.assertEqual(_NETWORK_ATTEMPTS, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
