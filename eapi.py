"""网易云 eapi 加密通道（纯标准库实现，不依赖 pycryptodome / cryptography）。

为什么需要这层
--------------
「一起听」有两套协议：

- **被邀请方**：明文 ``/api/listen/together/*`` 就够（本项目 v1 用的就是这套）。
- **房主模式（自己建房）**：``room/create``、``sync/playlist/get``、``sync/list/command/report``、
  ``play/command/report``、``heartbeat``、``end/v2`` 全都要走 eapi 加密通道。
  上游 MCP 文档说「纯 HTTP 建不了可维持的房间」，根因就是它全程用明文通道，
  建房后没有 eapi 心跳，房间在邀请送达前就死了。

eapi 协议（社区实测）
--------------------
::

    path   = /api/listen/together/room/create
    text   = json(payload + {header, e_r: true})
    digest = md5("nobody" + path + "use" + text + "md5forencrypt")
    data   = path + "-36cd479b6b5-" + text + "-36cd479b6b5-" + digest
    params = AES-128-ECB(data, key="e82ckenh8dichen8").hex().upper()

    请求：POST https://interface.music.163.com/eapi<path>，表单只有 params=...
    响应：多半也是 AES-128-ECB 密文，解出来才是 JSON。

这里只做密码学与报文拼装，HTTP 复用 :class:`ncm_client.NcmClient` 的 aiohttp 会话。
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Dict

EAPI_KEY = b"e82ckenh8dichen8"
EAPI_HOST = "https://interface.music.163.com"

# 客户端版本伪装。
# 官方 App 进房时会校验房间里另一方的客户端版本，太低直接弹
# 「对方当前版本较低，需升级至最新版本才可以一起听歌」。
# 8.10.90 这种老版本号就是踩这个坑的典型；这里跟随 App Store 的当前版本。
DEFAULT_APPVER = "9.6.32"
DEFAULT_VERSIONCODE = "906320"
DEFAULT_OSVER = "18.2"


# --------------------------------------------------------------------------- #
# AES-128 ECB（FIPS-197 标准实现，只保留 eapi 需要的最小集）
# --------------------------------------------------------------------------- #
def _build_sbox():
    """按 Rijndael 定义生成 S-box 与逆 S-box，避免手抄 256 项出错。"""
    sbox = [0] * 256
    inv = [0] * 256
    p = q = 1
    while True:
        # p *= 3
        p = p ^ ((p << 1) & 0xFF) ^ (0x1B if p & 0x80 else 0)
        # q /= 3  （等价于乘 0xF6）
        q ^= (q << 1) & 0xFF
        q ^= (q << 2) & 0xFF
        q ^= (q << 4) & 0xFF
        q &= 0xFF
        if q & 0x80:
            q ^= 0x09
        # 仿射变换
        x = (
            q
            ^ ((q << 1) | (q >> 7))
            ^ ((q << 2) | (q >> 6))
            ^ ((q << 3) | (q >> 5))
            ^ ((q << 4) | (q >> 4))
        ) & 0xFF
        x ^= 0x63
        sbox[p] = x
        inv[x] = p
        if p == 1:
            break
    sbox[0] = 0x63
    inv[0x63] = 0
    return sbox, inv


SBOX, INV_SBOX = _build_sbox()
RCON = [0x00, 0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1B, 0x36]


def _xtime(a: int) -> int:
    a <<= 1
    if a & 0x100:
        a ^= 0x11B
    return a & 0xFF


def _mul(a: int, b: int) -> int:
    """GF(2^8) 乘法。"""
    result = 0
    for _ in range(8):
        if b & 1:
            result ^= a
        b >>= 1
        a = _xtime(a)
    return result


def _expand_key(key: bytes):
    if len(key) != 16:
        raise ValueError("AES-128 需要 16 字节 key")
    words = [list(key[i * 4 : i * 4 + 4]) for i in range(4)]
    for index in range(4, 44):
        temp = list(words[index - 1])
        if index % 4 == 0:
            temp = temp[1:] + temp[:1]
            temp = [SBOX[b] for b in temp]
            temp[0] ^= RCON[index // 4]
        words.append([a ^ b for a, b in zip(words[index - 4], temp)])
    return words


def _add_round_key(state, words, round_index):
    for col in range(4):
        for row in range(4):
            state[4 * col + row] ^= words[4 * round_index + col][row]


def _sub_bytes(state, box):
    for i in range(16):
        state[i] = box[state[i]]


def _shift_rows(state):
    # 列主序：state[4*col + row]
    for row in range(1, 4):
        values = [state[4 * col + row] for col in range(4)]
        values = values[row:] + values[:row]
        for col in range(4):
            state[4 * col + row] = values[col]


def _inv_shift_rows(state):
    for row in range(1, 4):
        values = [state[4 * col + row] for col in range(4)]
        values = values[-row:] + values[:-row]
        for col in range(4):
            state[4 * col + row] = values[col]


def _mix_columns(state):
    for col in range(4):
        a0, a1, a2, a3 = state[4 * col : 4 * col + 4]
        state[4 * col + 0] = _mul(a0, 2) ^ _mul(a1, 3) ^ a2 ^ a3
        state[4 * col + 1] = a0 ^ _mul(a1, 2) ^ _mul(a2, 3) ^ a3
        state[4 * col + 2] = a0 ^ a1 ^ _mul(a2, 2) ^ _mul(a3, 3)
        state[4 * col + 3] = _mul(a0, 3) ^ a1 ^ a2 ^ _mul(a3, 2)


def _inv_mix_columns(state):
    for col in range(4):
        a0, a1, a2, a3 = state[4 * col : 4 * col + 4]
        state[4 * col + 0] = _mul(a0, 14) ^ _mul(a1, 11) ^ _mul(a2, 13) ^ _mul(a3, 9)
        state[4 * col + 1] = _mul(a0, 9) ^ _mul(a1, 14) ^ _mul(a2, 11) ^ _mul(a3, 13)
        state[4 * col + 2] = _mul(a0, 13) ^ _mul(a1, 9) ^ _mul(a2, 14) ^ _mul(a3, 11)
        state[4 * col + 3] = _mul(a0, 11) ^ _mul(a1, 13) ^ _mul(a2, 9) ^ _mul(a3, 14)


def _encrypt_block(block: bytes, words) -> bytes:
    state = list(block)
    _add_round_key(state, words, 0)
    for round_index in range(1, 10):
        _sub_bytes(state, SBOX)
        _shift_rows(state)
        _mix_columns(state)
        _add_round_key(state, words, round_index)
    _sub_bytes(state, SBOX)
    _shift_rows(state)
    _add_round_key(state, words, 10)
    return bytes(state)


def _decrypt_block(block: bytes, words) -> bytes:
    state = list(block)
    _add_round_key(state, words, 10)
    for round_index in range(9, 0, -1):
        _inv_shift_rows(state)
        _sub_bytes(state, INV_SBOX)
        _add_round_key(state, words, round_index)
        _inv_mix_columns(state)
    _inv_shift_rows(state)
    _sub_bytes(state, INV_SBOX)
    _add_round_key(state, words, 0)
    return bytes(state)


def pkcs7_pad(data: bytes, block_size: int = 16) -> bytes:
    pad = block_size - (len(data) % block_size)
    return data + bytes([pad]) * pad


def pkcs7_unpad(data: bytes) -> bytes:
    if not data:
        return data
    pad = data[-1]
    if 1 <= pad <= 16 and data[-pad:] == bytes([pad]) * pad:
        return data[:-pad]
    return data


def aes128_ecb_encrypt(data: bytes, key: bytes = EAPI_KEY) -> bytes:
    words = _expand_key(key)
    plain = pkcs7_pad(data)
    out = bytearray()
    for offset in range(0, len(plain), 16):
        out += _encrypt_block(plain[offset : offset + 16], words)
    return bytes(out)


def aes128_ecb_decrypt(data: bytes, key: bytes = EAPI_KEY) -> bytes:
    words = _expand_key(key)
    if len(data) % 16:
        data = data[: len(data) - len(data) % 16]
    out = bytearray()
    for offset in range(0, len(data), 16):
        out += _decrypt_block(data[offset : offset + 16], words)
    return pkcs7_unpad(bytes(out))


# --------------------------------------------------------------------------- #
# eapi 报文
# --------------------------------------------------------------------------- #
def build_params(path: str, payload: Dict[str, Any]) -> str:
    """把业务参数压成 eapi 的 ``params`` 表单值（大写 hex）。"""
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    digest = hashlib.md5(
        ("nobody" + path + "use" + text + "md5forencrypt").encode("utf-8")
    ).hexdigest()
    data = path + "-36cd479b6b5-" + text + "-36cd479b6b5-" + digest
    return aes128_ecb_encrypt(data.encode("utf-8")).hex().upper()


def decrypt_response(raw: bytes) -> str:
    """eapi 响应可能是密文也可能直接是 JSON，两种都吃。"""
    if not raw:
        return ""
    if raw.lstrip()[:1] in (b"{", b"["):
        return raw.decode("utf-8", "ignore")
    try:
        text = aes128_ecb_decrypt(raw).decode("utf-8", "ignore")
        if text.lstrip()[:1] in ("{", "["):
            return text
    except Exception:
        pass
    return raw.decode("utf-8", "ignore")


def default_header(cookie_jar: Dict[str, str]) -> Dict[str, Any]:
    """eapi 要求的 header 字段，缺了会被判非法请求。"""
    import time

    return {
        "osver": cookie_jar.get("osver") or DEFAULT_OSVER,
        "deviceId": cookie_jar.get("deviceId", ""),
        "appver": cookie_jar.get("appver") or DEFAULT_APPVER,
        "versioncode": cookie_jar.get("versioncode") or DEFAULT_VERSIONCODE,
        "mobilename": "",
        "buildver": str(int(time.time())),
        "resolution": "1920x1080",
        "__csrf": cookie_jar.get("__csrf", ""),
        "os": cookie_jar.get("os", "ios"),
        "channel": "netease",
        "requestId": "{}_{}".format(
            int(time.time() * 1000), 1000 + (int(time.time() * 1000) % 9000)
        ),
    }


def client_ua(appver: str = "", versioncode: str = "", osver: str = "") -> str:
    """和 header 保持一致的 iOS UA，避免 UA 与 appver 自相矛盾。"""
    return "NeteaseMusic {}/{} (iPhone; iOS {}; zh_CN)".format(
        appver or DEFAULT_APPVER,
        versioncode or DEFAULT_VERSIONCODE,
        osver or DEFAULT_OSVER,
    )