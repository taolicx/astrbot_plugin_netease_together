"""一起听邀请图片卡。

QQ 对 ark 卡（`com.tencent.structmsg` 那套）有客户端版本校验，协议端发出去
经常只显示「发送者版本过低，无法显示该内容」。图片卡不经过任何卡片校验：
封面 + 歌名 + 房间二维码，扫码就能进，最稳。
"""

from __future__ import annotations

import glob
import io
import os
from typing import Optional

try:
    from PIL import Image, ImageDraw, ImageFilter, ImageFont
except Exception:  # pragma: no cover
    Image = ImageDraw = ImageFilter = ImageFont = None  # type: ignore

try:
    import qrcode
except Exception:  # pragma: no cover
    qrcode = None  # type: ignore


W, H = 900, 640

# 容器里能用的中文字体，按优先级排。不同机器装的中文包不一样，全都试一遍。
FONT_DIR = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts")
FONT_CANDIDATES = (
    os.path.join(os.path.dirname(__file__), "assets", "*.tt*"),
    *(os.path.join(FONT_DIR, f) for f in ("msyh.ttc", "simhei.ttf", "simsun.ttc",
                                          "NotoSansCJK*.ttc", "SourceHanSans*.otf")),
    "/AstrBot/data/plugins/astrbot_plugin_netease_together/assets/*.ttf",
    "/AstrBot/data/plugins/astrbot_plugin_netease_together/assets/*.ttc",
    "/AstrBot/data/plugins/astrbot_plugin_qzone_ultra/qzone_bridge/assets/fonts/*Regular*.ttf",
    "/AstrBot/data/plugins/astrbot_plugin_music/fonts/*.ttf",
    "/AstrBot/data/plugins/astrbot_plugin_browser/resource/*.ttf",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/*.ttc",
    "/usr/share/fonts/**/*CJK*.tt*",
)

BOLD_CANDIDATES = (
    os.path.join(FONT_DIR, "msyhbd.ttc"),
    "/AstrBot/data/plugins/astrbot_plugin_netease_together/assets/*Bold*.tt*",
    "/AstrBot/data/plugins/astrbot_plugin_qzone_ultra/qzone_bridge/assets/fonts/*SemiBold*.ttf",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",
)

_font_path_cache: dict = {}


def set_font(path: str):
    _font_path_cache.clear()
    if path and os.path.isfile(path) and ImageFont is not None:
        try:
            ImageFont.truetype(path, 24)
        except OSError:
            return
        _font_path_cache.update(regular=path, bold=path)


def _find_font(bold: bool = False) -> Optional[str]:
    key = "bold" if bold else "regular"
    if key in _font_path_cache:
        return _font_path_cache[key]
    found = ""
    for pattern in (BOLD_CANDIDATES if bold else FONT_CANDIDATES):
        hits = sorted(glob.glob(pattern, recursive=True))
        if hits:
            found = hits[0]
            break
    if not found and bold:
        found = _find_font(False) or ""
    _font_path_cache[key] = found
    return found or None


def _font(size: int, bold: bool = False):
    if ImageFont is None:
        return None
    path = _find_font(bold)
    if not path:
        return ImageFont.load_default()
    try:
        return ImageFont.truetype(path, size)
    except Exception:
        return ImageFont.load_default()


def _rounded(size, radius: int, fill=(255, 255, 255, 255)):
    box = Image.new("RGBA", size, (0, 0, 0, 0))
    ImageDraw.Draw(box).rounded_rectangle(
        [(0, 0), (size[0] - 1, size[1] - 1)], radius=radius, fill=fill
    )
    return box


def _wrap(draw, text: str, font, max_width: int, max_lines: int = 2):
    """按像素宽度折行。中文没有空格，只能逐字量。"""
    lines, cur = [], ""
    for ch in str(text or ""):
        if draw.textlength(cur + ch, font=font) <= max_width:
            cur += ch
        else:
            lines.append(cur)
            cur = ch
            if len(lines) >= max_lines:
                break
    if cur and len(lines) < max_lines:
        lines.append(cur)
    if lines and len(lines) == max_lines:
        last = lines[-1]
        while last and draw.textlength(last + "…", font=font) > max_width:
            last = last[:-1]
        if last != lines[-1]:
            lines[-1] = last + "…"
    return lines


def _background(cover: Optional[bytes]):
    if cover:
        try:
            src = Image.open(io.BytesIO(cover)).convert("RGB")
            # 铺满：短边对齐后居中裁切
            scale = max(W / src.width, H / src.height)
            src = src.resize((int(src.width * scale) + 1, int(src.height * scale) + 1))
            left = (src.width - W) // 2
            top = (src.height - H) // 2
            bg = src.crop((left, top, left + W, top + H)).filter(
                ImageFilter.GaussianBlur(26)
            )
            overlay = Image.new("RGBA", (W, H), (10, 10, 14, 190))
            return Image.alpha_composite(bg.convert("RGBA"), overlay)
        except Exception:
            pass
    bg = Image.new("RGBA", (W, H), (22, 22, 28, 255))
    d = ImageDraw.Draw(bg)
    for y in range(H):  # 竖向渐变，没封面时也不至于一片死黑
        t = y / H
        d.line(
            [(0, y), (W, y)],
            fill=(
                int(22 + 18 * t),
                int(22 + 14 * t),
                int(30 + 24 * t),
                255,
            ),
        )
    return bg


def render_card(
    link: str,
    title: str = "一起听歌",
    desc: str = "",
    room_id: str = "",
    cover: Optional[bytes] = None,
) -> Optional[bytes]:
    """生成 900x640 的邀请卡 PNG，返回字节。失败返回 None。"""
    if Image is None or qrcode is None or not _find_font():
        return None

    img = _background(cover)
    draw = ImageDraw.Draw(img)

    has_thumb = False
    if cover:
        try:
            thumb = Image.open(io.BytesIO(cover)).convert("RGB").resize((250, 250))
            mask = _rounded((250, 250), 20)
            img.paste(thumb, (56, 168), mask)
            draw.rounded_rectangle(
                [(56, 168), (306, 418)], radius=20, outline=(255, 255, 255, 60), width=2
            )
            has_thumb = True
        except Exception:
            has_thumb = False

    x = 356 if has_thumb else 60
    max_w = 900 - x - 60

    f_label = _font(24)
    f_title = _font(50, bold=True)
    f_desc = _font(28)
    f_small = _font(22)
    f_qr = _font(24)

    draw.text((x, 120), "网易云音乐 · 一起听", font=f_label, fill=(255, 255, 255, 150))

    title_text = (title or "一起听歌").strip() or "一起听歌"
    lines = _wrap(draw, title_text, f_title, max_w, 2)
    y = 168
    for line in lines:
        draw.text((x, y), line, font=f_title, fill=(255, 255, 255, 255))
        y += 62

    sub = (desc or "点开进来和我一起听").strip()
    for line in _wrap(draw, sub, f_desc, max_w, 2)[:1]:
        draw.text((x, y + 8), line, font=f_desc, fill=(228, 228, 240, 235))
        y += 44

    if room_id:
        draw.text(
            (x, y + 14),
            "房间 {}".format(room_id.split("_")[0][:12]),
            font=f_small,
            fill=(255, 255, 255, 130),
        )

    # 二维码
    try:
        qr = qrcode.QRCode(
            version=None,
            error_correction=qrcode.constants.ERROR_CORRECT_M,
            box_size=8,
            border=1,
        )
        qr.add_data(link)
        qr.make(fit=True)
        qr_img = qr.make_image(fill_color=(16, 16, 20), back_color=(255, 255, 255))
        qr_img = qr_img.convert("RGB").resize((196, 196))
        box = _rounded((232, 232), 18, (255, 255, 255, 255))
        img.paste(box, (612, 300), box)
        img.paste(qr_img, (630, 318))
        draw.text((612, 548), "扫码进房间", font=f_qr, fill=(255, 255, 255, 210))
    except Exception:
        return None

    draw.text(
        (60, 590),
        "或在网易云里点开邀请链接",
        font=f_small,
        fill=(255, 255, 255, 120),
    )

    out = io.BytesIO()
    img.convert("RGB").save(out, format="PNG", optimize=True)
    return out.getvalue()


def self_check() -> str:
    """给运维用：报告字体和渲染是否就绪。"""
    parts = []
    parts.append("PIL={}".format("ok" if Image is not None else "missing"))
    parts.append("qrcode={}".format("ok" if qrcode is not None else "missing"))
    parts.append("font={}".format(os.path.basename(_find_font() or "") or "none"))
    parts.append("bold={}".format(os.path.basename(_find_font(True) or "") or "none"))
    return " ".join(parts)
