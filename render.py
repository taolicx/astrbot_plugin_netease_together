"""文本渲染层：统一把网易云数据变成聊天窗口里好看的样子。

聊天平台（QQ / Telegram）对长度敏感，这里所有列表类输出都做了截断。
"""

from __future__ import annotations

import os
import sys
from typing import Any, Dict, List

_PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
if _PLUGIN_DIR not in sys.path:
    sys.path.insert(0, _PLUGIN_DIR)

try:
    from .ncm_client import artist_text, duration_text
except ImportError:  # 兜底：插件目录被当作独立模块加载
    from ncm_client import artist_text, duration_text  # type: ignore

MAX_LINES = 12


def clip(text: str, limit: int = 1200) -> str:
    text = str(text or "")
    return text if len(text) <= limit else text[: limit - 20] + "\n…（已截断）"


def progress_bar(elapsed: float, duration: float, width: int = 12) -> str:
    if duration <= 0:
        return ""
    ratio = max(0.0, min(1.0, elapsed / duration))
    filled = int(round(ratio * width))
    return "▬" * filled + "▭" * (width - filled)


def fmt_clock(seconds: Any) -> str:
    try:
        total = int(max(0, float(seconds)))
    except (TypeError, ValueError):
        return "0:00"
    return "{:d}:{:02d}".format(total // 60, total % 60)


def fmt_song(song: Dict[str, Any], index: int = 0) -> str:
    head = "{}. ".format(index) if index else ""
    return "{}{} — {}（{}）  ID {}".format(
        head,
        song.get("name") or "未知歌曲",
        artist_text(song),
        duration_text(song.get("duration")),
        song.get("id") or "?",
    )


def fmt_song_list(songs: List[Dict[str, Any]], title: str = "", limit: int = MAX_LINES) -> str:
    lines = [title] if title else []
    for index, song in enumerate(songs[:limit], 1):
        lines.append(fmt_song(song, index))
    if len(songs) > limit:
        lines.append("…共 {} 首，只显示前 {}".format(len(songs), limit))
    return clip("\n".join(lines))


def fmt_candidates(
    songs: List[Dict[str, Any]], keyword: str = "", note: str = ""
) -> str:
    lines = []
    if note:
        lines.append(note)
    if keyword:
        lines.append("「{}」没找到唯一结果，选一个吧：".format(keyword))
    else:
        lines.append("选一个吧：")
    for index, song in enumerate(songs[:6], 1):
        lines.append(fmt_song(song, index))
    lines.append("→ 直接发「/一起听 加 ID」或「/ncm 歌词 ID」继续操作")
    return clip("\n".join(lines))


def fmt_lyric_window(
    window: List[Dict[str, Any]], title: str = "", hint: bool = True
) -> str:
    if not window:
        return title + "\n（这首歌没有时间轴歌词）" if title else "（没有时间轴歌词）"
    lines = [title] if title else []
    for item in window:
        prefix = "▶ " if item.get("current") else "   "
        lines.append("{}{:>6}".format(prefix, fmt_clock(item.get("time"))))
        lines[-1] += "  " + item.get("text", "")
    if hint:
        lines.append("（▶ 是此刻这一句）")
    return clip("\n".join(lines))


def fmt_comment_list(data: Dict[str, Any], song: Dict[str, Any] = None, page: int = 1) -> str:
    lines = []
    if song:
        lines.append("{} — {}".format(song.get("name"), artist_text(song)))
    lines.append(
        "共 {} 条评论 · 第 {} 页{}".format(
            data.get("total") or 0, page, "（还有更多）" if data.get("more") else ""
        )
    )
    hot = data.get("hot") or []
    if hot and page == 1:
        lines.append("— 热门 —")
        for index, item in enumerate(hot[:5], 1):
            lines.append(
                "{}. [{}] {}（{} 赞）".format(
                    index, item.get("nickname"), item.get("content"), item.get("liked")
                )
            )
    items = data.get("items") or []
    if items:
        lines.append("— 最新 —")
        for index, item in enumerate(items[:8], 1):
            lines.append(
                "{}. [{}] {}".format(index, item.get("nickname"), item.get("content"))
            )
    if not hot and not items:
        lines.append("还没有评论，你可以发第一条。")
    return clip("\n".join(lines), 1500)


def fmt_snapshot(snapshot: Dict[str, Any], with_lyric: bool = False, lean: bool = False) -> str:
    """一起听房间状态。lean=True 是给对话用的，不要工程术语、不要房间号。"""
    song = snapshot.get("song") or {}
    ids = snapshot.get("ids") or []
    song_name = song.get("name") or ("ID " + str(snapshot.get("songId") or ""))
    artist = artist_text(song)
    status = (snapshot.get("playStatus") or "UNKNOWN").upper()
    elapsed = float(snapshot.get("elapsed") or 0)
    duration = float(snapshot.get("duration") or 0)
    pending = snapshot.get("formerSong") or {}
    lines: List[str] = []

    if lean:
        # 对话里就像一个人在跟你说话
        if snapshot.get("hostUnknown"):
            ps = snapshot.get("pendingSong") or {}
            if ps.get("name"):
                # 我刚点了一首，还没被对端确认：说清楚我做了什么，别装傻
                lines.append(
                    "我给你点了《{}》— {}，已经在房间里了，".format(
                        ps.get("name"), "、".join(ps.get("artists") or [])
                    )
                )
                lines.append("你手机那边还没跟上，网易云停在一起听界面上它就会跳过去。")
            else:
                # 房间最后一条命令是我发的，房主端一直没上报 → 真的不知道人家在放什么
                lines.append("我这边只看到我自己的操作，你手机那边好像没跟房间同步了，")
                lines.append("所以我说不准你现在放到哪首——要不你再点一次一起听里的「加入」？")
            return clip("\n".join(lines), 600)
        if not snapshot.get("songId"):
            lines.append("房间里还没歌呢，想听什么我给你放。")
        elif status == "PAUSE":
            lines.append(
                "现在放到《{}》— {}，{}，先给你按了暂停。".format(
                    song_name, artist, fmt_clock(elapsed)
                )
            )
        elif duration and elapsed >= duration - 1:
            lines.append("《{}》— {} 刚放完，等下一首呢。".format(song_name, artist))
        else:
            lines.append(
                "在听《{}》— {}，{}了。".format(song_name, artist, fmt_clock(elapsed))
            )
        if pending.get("name"):
            lines.append(
                "（我点了《{}》，你那边还没跳，网易云切到前台我就跟得上）".format(
                    pending.get("name")
                )
            )
        return clip("\n".join(lines), 600)

    lines.append("🎧 一起听房间 {}".format(snapshot.get("roomId") or ""))
    if not snapshot.get("songId"):
        lines.append("房间里还没有在放的歌。")
    else:
        lines.append("正在放：{} — {}".format(song_name, artist))
        status_text = {"PLAY": "播放中", "PAUSE": "已暂停"}.get(status, status)
        bar = progress_bar(elapsed, duration)
        if bar:
            if duration and elapsed >= duration - 1 and status != "PAUSE":
                lines.append(
                    "{} {} / {} · 这首放完了，等下一首".format(
                        bar, fmt_clock(duration), fmt_clock(duration)
                    )
                )
            else:
                lines.append(
                    "{} {} / {} · {}".format(
                        bar, fmt_clock(elapsed), fmt_clock(duration), status_text
                    )
                )
        else:
            lines.append("{} · {}".format(fmt_clock(elapsed), status_text))
        if len(ids) > 1:
            lines.append(
                "列表第 {} / {} 首".format((snapshot.get("index") or 0) + 1, len(ids))
            )

    partner = snapshot.get("partner") or {}
    if snapshot.get("together") or partner:
        who = partner.get("nickname") or ""
        if not who:
            uid = partner.get("userId") or snapshot.get("partnerId") or ""
            who = "对方（ID {}）".format(uid) if uid else "对方"
        lines.append("👥 正在和 {} 一起听".format(who))
    elif snapshot.get("roomId"):
        lines.append("👥 就我一个人在房间里，等你进来")

    if pending.get("name"):
        age = snapshot.get("selfCmdAge")
        when = ""
        if isinstance(age, (int, float)) and age >= 0:
            when = "{} 分钟前".format(int(age // 60)) if age >= 120 else "{} 秒前".format(int(age))
        lines.append("")
        lines.append("我{}点过《{}》，你那边还没跳（切到前台才会生效）".format(when, pending.get("name")))

    if with_lyric and snapshot.get("lyrics"):
        lines.append("— 此刻 —")
        for item in snapshot["lyrics"]:
            if item.get("current"):
                lines.append("▶ " + item.get("text", ""))
                break
        upcoming = [i for i in snapshot["lyrics"] if not i.get("current")][:3]
        for item in upcoming:
            lines.append("　 " + item.get("text", ""))
    return clip("\n".join(lines), 1200)


HELP_TEXT = """网易云一起听 · 指令表

账号（管理员私聊）
  /ncm 登出
  /ncm cookie MUSIC_U=…; __csrf=…
  /ncm 登录 手机号 密码      （网页同款手机登录）
  /ncm 扫码                  （发二维码，手机确认）
  /ncm 状态

听歌
  /ncm 搜 关键字
  /ncm 歌 ID                 （详情）
  /ncm 词 ID|关键字          （歌词）
  /ncm 评论 ID [页]
  /ncm 评歌 ID 内容          （写评论）
  /ncm 歌单 [ID]
  /ncm 推荐
  /ncm 排行 [all]
  /ncm 喜欢 ID
  /ncm 私信                  （看私信会话，谁发过、几条未读）
  /ncm 私信 记录 用户ID      （和这个人的一起听记录：次数 / 总时长）
  /ncm 私信 用户ID 内容
  /ncm 音频 ID               （播放直链，无版权/VIP 取不到）
  /点歌 歌名 歌手             （= /ncm 搜，顺手）

一起听
  /一起听 建房                （建房并发送网易云邀请链接）
  /一起听 链接                （核对房主后只发当前邀请）
  /一起听 进房检测            （管理员私聊，观察 30 秒）
  /一起听 检测结果            （查看听友和心跳记录）
  /一起听 邀请 网易云ID        （发原生邀请；不行就给链接）
  /一起听 加入 房间号 邀请人ID   （接受别人的邀请进房）
  /一起听 状态
  /一起听 房间                （房间播放列表）
  /一起听 加 歌名|ID          （不在列表就先 ADD 再 GOTO）
  /一起听 切 歌名|ID
  /一起听 删 歌曲ID           （从房间歌单删掉一首）
  /一起听 清空                （清空房间歌单）
  /一起听 拖 歌曲ID 位置       （把歌挪到第 N 位，从 1 数）
  /一起听 模式 随机|顺序|单曲   （切播放模式）
  /一起听 红心                （红心当前这首）
  /一起听 暂停 | 继续
  /一起听 快进 秒数 | 下一首 | 上一首
  /一起听 歌词                （此刻唱到哪句）
  /一起听 订阅 | 退订          （换歌自动播报）
  /一起听 记忆 | 日报 | 周报
  /一起听 聊天 QQ｜网易云｜双通道 （管理员私聊）
  /一起听 绑定                （客户 QQ 私聊，获取 3 分钟绑定码）
  绑定 八位码                  （在网易云一起听对话中发送）
  /一起听 绑定状态 | 确认绑定 | 解绑 （回本人 QQ 私聊）
  /一起听 选歌 [心情]          （房主，排下一首）
  /一起听 共同歌单             （同步私密歌单）
  /一起听 清除记忆 确认
  /一起听 接管                （管理员私聊）
  /一起听 诊断                （查登录 / eapi / 房间哪层出问题）
  /一起听 退出

说明
  · 两种玩法：① /一起听 建房 自己开房，对方点链接进来；② 对方建房，你 加入。
  · 机器人不是房主时（你自己建房、它加入）也能切歌/暂停/拖进度，
    但手机上可能滞后几秒，而且连发多条只有最后一条生效。
  · 共同时间是根据房间上报估算的，手机暂停和进度可能有延迟。
  · 房间绑定到建房或入房会话，账号操作仅限管理员私聊。
  · 加歌后自动等对端同步再切歌；同步失败会提示重新「一起听 状态」。
"""


def help_text() -> str:
    return clip(HELP_TEXT, 2000)
