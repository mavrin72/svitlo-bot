"""Малює картку графіка відключень (PNG) для Telegram."""

import io
import os
from datetime import timedelta

from PIL import Image, ImageDraw, ImageFont

HERE = os.path.dirname(os.path.abspath(__file__))
FONT_PATH = os.environ.get("FONT_PATH", os.path.join(HERE, "assets", "Manrope.ttf"))
AVATAR = os.path.join(HERE, "assets", "avatar.png")

W = 1080
PAD = 48
BG_TOP, BG_BOTTOM = (16, 22, 52), (8, 11, 28)
CARD = (27, 35, 71)
TEXT = (238, 242, 255)
MUTED = (140, 150, 190)
ON = (126, 217, 87)
OFF = (255, 92, 108)
NODATA = (55, 63, 100)
YELLOW = (255, 214, 10)

MONTHS = ["січня", "лютого", "березня", "квітня", "травня", "червня", "липня",
          "серпня", "вересня", "жовтня", "листопада", "грудня"]
WEEKDAYS = ["пн", "вт", "ср", "чт", "пт", "сб", "нд"]

_font_cache = {}


def font(size, weight=500):
    key = (size, weight)
    if key not in _font_cache:
        try:
            f = ImageFont.truetype(FONT_PATH, size)
            try:
                f.set_variation_by_axes([weight])
            except Exception:
                pass
        except OSError:  # запасний шрифт, якщо Manrope не завантажився
            name = "DejaVuSans-Bold.ttf" if weight >= 650 else "DejaVuSans.ttf"
            try:
                f = ImageFont.truetype(name, int(size * 0.9))
            except OSError:
                f = ImageFont.load_default()
        _font_cache[key] = f
    return _font_cache[key]


def _gradient(h):
    img = Image.new("RGB", (W, h))
    d = ImageDraw.Draw(img)
    for y in range(h):
        t = y / max(1, h - 1)
        d.line([(0, y), (W, y)], fill=tuple(int(a + (b - a) * t) for a, b in zip(BG_TOP, BG_BOTTOM)))
    return img


def _avatar(size):
    try:
        av = Image.open(AVATAR).convert("RGBA").resize((size, size), Image.LANCZOS)
    except OSError:
        return None
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, size, size), fill=255)
    av.putalpha(mask)
    return av


def _bar(d, x, y, w, h, day, now_frac=None):
    """Шкала доби з 48 слотів по 30 хв."""
    d.rounded_rectangle((x, y, x + w, y + h), radius=h // 2, fill=NODATA)
    if day:
        seg = w / 48
        keys = sorted(day)
        # зливаємо сусідні однакові слоти, щоб не було швів
        i = 0
        while i < len(keys):
            j = i
            while j + 1 < len(keys) and day[keys[j + 1]] == day[keys[i]]:
                j += 1
            x0 = x + i * seg
            x1 = x + (j + 1) * seg
            color = OFF if day[keys[i]] == 2 else ON
            r = h // 2 if (i == 0 or j == len(keys) - 1) else 0
            d.rounded_rectangle((x0, y, x1, y + h), radius=r, fill=color)
            if i != 0:
                d.rectangle((x0, y, x0 + min(r, x1 - x0), y + h), fill=color)
            if j != len(keys) - 1:
                d.rectangle((max(x0, x1 - r), y, x1, y + h), fill=color)
            i = j + 1
    # поділки годин
    for hr in range(0, 25, 3):
        tx = x + w * hr / 24
        if 0 < hr < 24:
            d.line([(tx, y + h + 2), (tx, y + h + 7)], fill=MUTED, width=2)
        label = f"{hr:02d}"
        tw = d.textlength(label, font=font(20, 600))
        d.text((min(max(tx - tw / 2, x), x + w - tw), y + h + 10), label, font=font(20, 600), fill=MUTED)
    if now_frac is not None:
        nx = x + w * now_frac
        d.rounded_rectangle((nx - 3, y - 6, nx + 3, y + h + 6), radius=3, fill=TEXT)
        d.polygon([(nx - 10, y - 14), (nx + 10, y - 14), (nx, y - 4)], fill=TEXT)


def _fmt_h(h):
    return f"{h:g}"


def render(items, now, status_fn, slots_fn, title_suffix=""):
    """items: список (region_dict, queue). Повертає PNG-байти."""
    today = now.date()
    tomorrow = today + timedelta(days=1)
    header_h = 190
    block_h = 470
    footer_h = 70
    H = header_h + block_h * len(items) + footer_h
    img = _gradient(H).convert("RGBA")
    d = ImageDraw.Draw(img)

    # --- шапка
    av = _avatar(118)
    if av:
        glow = Image.new("RGBA", (150, 150), (0, 0, 0, 0))
        ImageDraw.Draw(glow).ellipse((0, 0, 150, 150), fill=(126, 217, 87, 60))
        img.alpha_composite(glow, (PAD - 16, 30))
        img.alpha_composite(av, (PAD, 46))
    tx = PAD + 150
    d.text((tx, 52), "Електрожаба", font=font(56, 800), fill=TEXT)
    sub = f"{WEEKDAYS[now.weekday()]}, {now.day} {MONTHS[now.month - 1]} · {now:%H:%M}{title_suffix}"
    d.text((tx, 122), sub, font=font(28, 500), fill=MUTED)
    # блискавка
    bx, by = W - PAD - 40, 60
    d.polygon([(bx + 22, by), (bx, by + 44), (bx + 16, by + 44), (bx + 6, by + 80),
               (bx + 40, by + 32), (bx + 24, by + 32), (bx + 34, by)], fill=YELLOW)

    # --- картки
    y = header_h
    for region, queue in items:
        cx0, cx1 = PAD, W - PAD
        d.rounded_rectangle((cx0, y, cx1, y + block_h - 28), radius=32, fill=CARD)
        name = region["name_ua"].replace(" область", " обл.")
        d.text((cx0 + 36, y + 30), name, font=font(34, 800), fill=TEXT)
        qtxt = f"черга {queue}"
        qw = d.textlength(qtxt, font=font(30, 800))
        d.rounded_rectangle((cx1 - 36 - qw - 36, y + 26, cx1 - 36, y + 76), radius=25, fill=YELLOW)
        d.text((cx1 - 36 - qw - 18, y + 33), qtxt, font=font(30, 800), fill=(20, 20, 30))

        is_off, nxt = status_fn(region, queue, now)
        if is_off is None:
            pill, ptxt = NODATA, "Немає даних"
        else:
            pill = OFF if is_off else ON
            ptxt = "Світла немає" if is_off else "Світло є"
            if nxt:
                mins = max(0, int((nxt - now).total_seconds() // 60))
                hh, mm = divmod(mins, 60)
                left = f"{hh} год {mm:02d} хв" if hh else f"{mm} хв"
                verb = "увімкнуть" if is_off else "вимкнуть"
                when = nxt.strftime("%H:%M") + ("" if nxt.date() == today else " завтра")
                ptxt += f"  ·  {verb} о {when} (через {left})"
        if region.get("emergency"):
            ptxt += "  ·  АВАРІЙНІ!"
        d.ellipse((cx0 + 36, y + 104, cx0 + 60, y + 128), fill=pill)
        d.text((cx0 + 74, y + 98), ptxt, font=font(28, 700), fill=TEXT)

        by = y + 168
        for date, label, show_now in ((today, "Сьогодні", True), (tomorrow, "Завтра", False)):
            day = slots_fn(region, queue, date.isoformat())
            info = f"{label} {date:%d.%m}"
            d.text((cx0 + 36, by), info, font=font(26, 700), fill=TEXT)
            if day:
                off_h = sum(1 for v in day.values() if v == 2) / 2
                extra = f"без світла {_fmt_h(off_h)} год" if off_h else "без відключень"
            else:
                extra = "графіка ще немає"
            ew = d.textlength(extra, font=font(24, 600))
            d.text((cx1 - 36 - ew, by + 2), extra, font=font(24, 600), fill=OFF if day and off_h else MUTED)
            frac = (now.hour * 60 + now.minute) / 1440 if show_now else None
            _bar(d, cx0 + 36, by + 56, cx1 - cx0 - 72, 34, day, frac)
            by += 128
        y += block_h

    # --- підвал
    d.ellipse((PAD, H - 50, PAD + 18, H - 32), fill=ON)
    d.text((PAD + 28, H - 56), "світло є", font=font(22, 600), fill=MUTED)
    d.ellipse((PAD + 150, H - 50, PAD + 168, H - 32), fill=OFF)
    d.text((PAD + 178, H - 56), "немає", font=font(22, 600), fill=MUTED)
    src = "ква! дані: UA-power-outages-monitor"
    d.text((W - PAD - d.textlength(src, font=font(20, 500)), H - 54), src, font=font(20, 500), fill=MUTED)

    buf = io.BytesIO()
    img.convert("RGB").save(buf, "PNG", optimize=True)
    return buf.getvalue()
