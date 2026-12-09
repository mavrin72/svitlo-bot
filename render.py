"""Картинка-«віджет» графіка відключень (PNG): світла тема, усі 24 години по пів години, «зараз»."""

import io
import os

from PIL import Image, ImageDraw, ImageFont

HERE = os.path.dirname(os.path.abspath(__file__))
FONT_PATH = os.environ.get("FONT_PATH", os.path.join(HERE, "assets", "Manrope.ttf"))

S = 3                     # масштаб: макет у «css-пікселях», картинка в 3 рази щільніша
W = 360                   # ширина макета
PAD = 20

BG = (255, 255, 255)
TX = (20, 22, 26)
HINT = (142, 147, 155)
DIM = (196, 199, 204)
AMBER = (234, 166, 48)
AMBER_D = (248, 226, 186)
LINE = (237, 237, 238)
LINE_D = (246, 246, 247)

MONTHS = ["січня", "лютого", "березня", "квітня", "травня", "червня", "липня",
          "серпня", "вересня", "жовтня", "листопада", "грудня"]

_fonts = {}


def font(size, weight=400):
    key = (size, weight)
    if key not in _fonts:
        try:
            f = ImageFont.truetype(FONT_PATH, int(size * S))
            try:
                f.set_variation_by_axes([weight])
            except Exception:
                pass
        except OSError:
            f = ImageFont.truetype("DejaVuSans-Bold.ttf" if weight >= 600 else "DejaVuSans.ttf", int(size * S * .92))
        _fonts[key] = f
    return _fonts[key]


def p2(n):
    return f"{n:02d}"


def hm(m):
    m %= 1440
    return f"{m // 60:02d}:{m % 60:02d}"


def dur(m):
    h, r = divmod(int(m), 60)
    return (f"{h} год" + (f" {r} хв" if r else "")) if h else f"{r} хв"


class Canvas:
    def __init__(self, h):
        self.img = Image.new("RGB", (W * S, int(h * S)), BG)
        self.d = ImageDraw.Draw(self.img)

    def text(self, x, y, s, size, weight=400, fill=TX, anchor="la"):
        self.d.text((x * S, y * S), s, font=font(size, weight), fill=fill, anchor=anchor)
        return self.d.textlength(s, font=font(size, weight)) / S

    def width(self, s, size, weight=400):
        return self.d.textlength(s, font=font(size, weight)) / S

    def rect(self, x0, y0, x1, y1, r, fill=None, outline=None):
        self.d.rounded_rectangle((x0 * S, y0 * S, x1 * S, y1 * S), radius=r * S, fill=fill,
                                 outline=outline, width=max(1, S // 2) if outline else 0)

    def line(self, pts, fill, w):
        self.d.line([(x * S, y * S) for x, y in pts], fill=fill, width=int(w * S), joint="curve")

    def ellipse(self, x0, y0, x1, y1, fill=None, outline=None, w=1):
        self.d.ellipse((x0 * S, y0 * S, x1 * S, y1 * S), fill=fill, outline=outline, width=int(w * S))


def bulb(c, x, y, on):
    """Лампочка 40×40: горить (бурштин, промені) або сіра."""
    k = 40 / 24
    P = lambda a, b: (x + a * k, y + b * k)  # noqa: E731
    stroke = (217, 154, 30) if on else (197, 201, 207)
    if on:
        for a, b, cc, dd in ((12, .8, 12, 2.2), (4.2, 4, 5.2, 5), (19.8, 4, 18.8, 5), (1.6, 10.5, 3, 10.5),
                             (21, 10.5, 22.4, 10.5)):
            c.line([P(a, b), P(cc, dd)], AMBER, 1.3 * k)
    # скло: коло + шийка
    cx, cy, r = 12, 10.5, 6
    c.ellipse(*P(cx - r, cy - r), *P(cx + r, cy + r), fill=(255, 217, 119) if on else None, outline=stroke, w=1.3 * k)
    neck = [P(9.5, 15.3), P(9.5, 18), P(14.5, 18), P(14.5, 15.3)]
    if on:
        c.d.polygon([(a * S, b * S) for a, b in [P(8.6, 14.6), P(9.6, 18), P(14.4, 18), P(15.4, 14.6)]],
                    fill=(255, 217, 119))
    c.line(neck, stroke, 1.3 * k)
    base = (185, 134, 31) if on else stroke
    c.line([P(9.8, 20.2), P(14.2, 20.2)], base, 1.3 * k)
    c.line([P(10.6, 22.2), P(13.4, 22.2)], base, 1.3 * k)


def off_ranges(day):
    rows, s0, tot = [], -1, 0
    for i in range(49):
        off = i < 48 and day[i] == "1"
        if off:
            tot += 30
            if s0 < 0:
                s0 = i
        if not off and s0 >= 0:
            rows.append((s0 * 30, i * 30))
            s0 = -1
    return rows, tot


def hours_grid(c, y, day, now_min, mark=None):
    """Дві смуги по 12 годин; кожна година — дві половинки. Повертає нову y."""
    gap = 5
    cw = (W - 2 * PAD - gap * 11) / 12
    for r in range(2):
        for q in range(r * 12, r * 12 + 12):
            x = PAD + (q - r * 12) * (cw + gap)
            past = now_min is not None and (q + 1) * 60 <= now_min
            cur = now_min is not None and q == now_min // 60
            hw = (cw - 2) / 2
            for hf in range(2):
                v = day[q * 2 + hf] if day else "-"
                bx = x + hf * (hw + 2)
                if v == "-":
                    c.rect(bx, y, bx + hw, y + 26, 3, outline=LINE)
                elif v == "0":
                    c.rect(bx, y, bx + hw, y + 26, 3, fill=AMBER_D if past else AMBER)
                else:
                    c.rect(bx, y, bx + hw, y + 26, 3, fill=LINE_D if past else LINE)
                if mark and mark[q * 2 + hf] == "1":  # що змінилось — темна риска над половинкою
                    c.rect(bx, y - 6, bx + hw, y - 3, 1.5, fill=TX)
            col, wt = (TX, 700) if cur else ((DIM if past else HINT), 500)
            c.text(x + cw / 2, y + 32, p2(q), 10.5, wt, col, anchor="mt")
            if cur:
                c.ellipse(x + cw / 2 - 2, y + 49, x + cw / 2 + 2, y + 53, fill=TX)
        y += 26 + 36
    return y - 4


def intervals(c, y, day, now_min, mark=None):
    c.line([(PAD, y), (W - PAD, y)], LINE, 1 / S * 2)
    y += 14
    if not day:
        c.text(PAD, y, "Графіка ще немає", 13, 500, HINT)
        return y + 20
    rows, tot = off_ranges(day)
    if not rows:
        c.text(PAD, y, "Відключень не заплановано", 13, 500, HINT)
        return y + 20
    c.text(PAD, y, f"Без світла · {dur(tot)}", 13, 500, HINT)
    if mark and "1" in mark:
        tw = c.width("змінилось", 13, 500)
        c.text(W - PAD, y, "змінилось", 13, 500, HINT, anchor="ra")
        c.rect(W - PAD - tw - 22, y + 7, W - PAD - tw - 8, y + 10, 1.5, fill=TX)
    y += 22
    x = PAD
    for a, b in rows:
        s = f"{hm(a)}–{'24:00' if b == 1440 else hm(b)}"
        w = c.width(s, 15, 500)
        if x + w > W - PAD:
            x, y = PAD, y + 22
        c.text(x, y, s, 15, 500, DIM if now_min is not None and b <= now_min else TX)
        x += w + 18
    return y + 24


def render_card(name, now, today, tomorrow, marks=(None, None)):
    """name — «Хмельницька · 1.1»; today/tomorrow — по 48 символів (1 — немає світла, 0 — є, - — невідомо)
    або None. Повертає PNG."""
    nm = now.hour * 60 + now.minute
    c = Canvas(900)
    y = 18
    # власна назва — темним і жирніше, черга поруч сірим; дата праворуч скорочується, якщо тісно
    if " · черга " in name:
        title, q = name.rsplit(" · черга ", 1)
        parts = [[title, 13, 600, TX], [f" · черга {q}", 13, 500, HINT]]
    else:
        parts = [[name, 13, 500, HINT]]
    room = W - 2 * PAD - 14
    when = f"{now.day} {MONTHS[now.month - 1]}, {now:%H:%M}"
    tw = lambda: sum(c.width(p[0], p[1], p[2]) for p in parts)  # noqa: E731
    if tw() + c.width(when, 13, 500) > room:
        when = f"{now:%H:%M}"
    while tw() + c.width(when, 13, 500) > room and len(parts[0][0]) > 4:
        parts[0][0] = parts[0][0].rstrip("…")[:-1].rstrip() + "…"
    x = PAD
    for s_, sz, wt, col in parts:
        x += c.text(x, y, s_, sz, wt, col)
    c.text(W - PAD, y, when, 13, 500, HINT, anchor="ra")

    # герой
    i0 = nm // 30
    cur = today[i0] if today else "-"
    y += 34
    if cur == "-":
        hero = [("Графіка немає", 300)]
        sub = "На цей час даних немає" if today else "Дані ще не опубліковані"
    else:
        allv = today + (tomorrow or "")
        nx = next((j * 30 for j in range(i0 + 1, len(allv)) if allv[j] != "-" and allv[j] != cur), None)
        if nx is not None:
            verb = "Світло буде" if cur == "1" else "Світло вимкнуть"
            hero = ([(verb + " ", 300), ("опівночі", 600)] if nx == 1440 else
                    [(verb + (" завтра" if nx > 1440 else "") + " о ", 300), (hm(nx), 600)])
            sub = ("Зараз світла немає · " if cur == "1" else "Зараз світло є · ") + "через " + dur(nx - nm)
        else:
            hero = [("Світла немає" if cur == "1" else "Світло є", 300)] + (
                [(" до ", 300), ("24:00", 600)] if not tomorrow else [])
            sub = "Графіка на завтра ще немає" if not tomorrow else "До кінця графіка без змін"
    hs = 23
    while hs > 16 and sum(c.width(s, hs, wt) for s, wt in hero) > W - 2 * PAD - 52:
        hs -= .5
    x = PAD
    for s, wt in hero:
        x += c.text(x, y + (23 - hs) * .8, s, hs, wt)
    c.text(PAD, y + 34, sub, 14, 400, HINT)
    bulb(c, W - PAD - 40, y + 2, cur == "0")
    y += 70

    y = hours_grid(c, y, today, nm, marks[0])
    y = intervals(c, y + 6, today, nm, marks[0])

    if tomorrow:
        t = now.date().toordinal() + 1
        from datetime import date as _d
        td = _d.fromordinal(t)
        y += 14
        c.text(PAD, y, f"Завтра, {td.day} {MONTHS[td.month - 1]}", 15, 600)
        y += 30
        y = hours_grid(c, y, tomorrow, None, marks[1])
        y = intervals(c, y + 6, tomorrow, None, marks[1])

    c.img = c.img.crop((0, 0, W * S, int((y + 8) * S)))
    buf = io.BytesIO()
    c.img.save(buf, "PNG", optimize=True)
    return buf.getvalue()
