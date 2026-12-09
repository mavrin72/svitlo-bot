"""Електрожаба 🐸⚡ — Telegram-бот графіків відключень світла.

Запускається з GitHub Actions кожні ~10 хвилин (одноразово, без постійного процесу):
  1. забирає нові повідомлення/кнопки з Telegram (getUpdates) і відповідає на них;
  2. завантажує актуальні графіки;
  3. надсилає підписникам попередження перед вимкненням/увімкненням
     і картку з графіком, якщо він змінився або з'явився на завтра.

Кожен користувач може підписатися на кілька черг у різних областях.
Стан зберігається в state.json, між запусками його переносить actions/cache.

Джерело даних: агрегатор https://github.com/chaichuk/UA-power-outages-monitor
"""

import hashlib
from html import escape as html_escape
import json
import os
import random
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo


DATA_URL = os.environ.get(
    "DATA_URL",
    "https://raw.githubusercontent.com/chaichuk/UA-power-outages-monitor/main/artifacts/last-message.json",
)
TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
ADMIN_CHAT = os.environ.get("ADMIN_CHAT_ID", "").strip()  # секрет: твій chat_id — /stats працює тільки там
STATE_FILE = os.environ.get("STATE_FILE", "state.json")
LEAD_MIN = int(os.environ.get("LEAD_MINUTES", "30"))  # за скільки хвилин попереджати
DEFAULT_REGION = os.environ.get("DEFAULT_REGION", "khmelnytska-oblast")
MAX_ITEMS = 12        # максимум черг на одного користувача
MAX_TITLE = 24        # довжина власної назви черги
PER_IMAGE = 4         # скільки черг малювати на одній картинці
TZ = ZoneInfo("Europe/Kyiv")

OFF = 2  # у джерелі: 1 — світло є, 2 — світла немає


# ---------------------------------------------------------------- Telegram

def _post(method, data, headers=None):
    req = urllib.request.Request(f"https://api.telegram.org/bot{TOKEN}/{method}", data=data,
                                 headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        print(f"Telegram {method} error {e.code}: {body}")
        return {"ok": False, "error_code": e.code, "description": body}
    except urllib.error.URLError as e:
        print(f"Telegram {method} network error: {e.reason}")
        return {"ok": False, "description": f"network error: {e.reason}"}


def tg(method, **params):
    if not TOKEN:
        print(f"[dry-run] {method}: {json.dumps(params, ensure_ascii=False)[:300]}")
        return {"ok": True, "result": []}
    data = urllib.parse.urlencode(
        {k: json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v
         for k, v in params.items()}
    ).encode()
    return _post(method, data)


SILENT = False  # вмикає notify() для нічних сповіщень без звуку


def send(chat_id, text, keyboard=None):
    params = {"chat_id": chat_id, "text": text, "parse_mode": "HTML",
              "disable_web_page_preview": "true"}
    if SILENT:
        params["disable_notification"] = "true"
    if keyboard:
        params["reply_markup"] = {"inline_keyboard": keyboard}
    return tg("sendMessage", **params)


def send_photo(chat_id, png, caption="", keyboard=None):
    if not TOKEN:
        path = f"/tmp/dry_{chat_id}_{uuid.uuid4().hex[:6]}.png"
        with open(path, "wb") as f:
            f.write(png)
        print(f"[dry-run] sendPhoto -> {path}: {caption[:200]}")
        return {"ok": True}
    boundary = uuid.uuid4().hex
    fields = {"chat_id": str(chat_id), "caption": caption, "parse_mode": "HTML"}
    if SILENT:
        fields["disable_notification"] = "true"
    if keyboard:
        fields["reply_markup"] = json.dumps({"inline_keyboard": keyboard}, ensure_ascii=False)
    body = b""
    for k, v in fields.items():
        body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n").encode()
    body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"photo\"; filename=\"svitlo.png\"\r\n"
             f"Content-Type: image/png\r\n\r\n").encode() + png + f"\r\n--{boundary}--\r\n".encode()
    return _post("sendPhoto", body, {"Content-Type": f"multipart/form-data; boundary={boundary}"})


def edit(chat_id, message_id, keyboard, text=None):
    if text is not None:
        return tg("editMessageText", chat_id=chat_id, message_id=message_id, text=text,
                  parse_mode="HTML", reply_markup={"inline_keyboard": keyboard})
    return tg("editMessageReplyMarkup", chat_id=chat_id, message_id=message_id,
              reply_markup={"inline_keyboard": keyboard})


# ---------------------------------------------------------------- дані

def load_data():
    with urllib.request.urlopen(DATA_URL, timeout=30) as r:
        d = json.load(r)
    return {reg["cpu"]: reg for reg in d["regions"]}


def slots(region, queue, date):
    """Словник 'HH:MM' -> 1/2 на дату (str YYYY-MM-DD), або None якщо графіка немає."""
    return region.get("schedule", {}).get(queue, {}).get(date)


def short_name(region):
    return region["name_ua"].replace(" область", " обл.")


def label(region, queue):
    return f"{short_name(region)}, черга {queue}"


def disp(region, queue, title=None):
    """Назва для людей: власна («Дім · черга 1.1») або область з чергою. Без HTML-екранування."""
    return f"{title} · черга {queue}" if title else label(region, queue)


def timeline(region, queue, now):
    """Послідовність (datetime, is_off) по 30-хв слотах від сьогодні 00:00 до кінця відомих даних."""
    res = []
    for offset in (0, 1):
        d = (now + timedelta(days=offset)).date()
        day = slots(region, queue, d.isoformat())
        if not day:
            break
        for t in sorted(day):
            h, m = map(int, t.split(":"))
            res.append((datetime(d.year, d.month, d.day, h, m, tzinfo=TZ), day[t] == OFF))
    return res


def current_and_next(region, queue, now):
    """(зараз_без_світла, час_наступної_зміни або None)."""
    cur = None
    for ts, off in timeline(region, queue, now):
        if ts <= now:
            cur = off
        elif cur is not None and off != cur:
            return cur, ts
    return cur, None


def fmt_delta(delta):
    mins = max(0, int(delta.total_seconds() // 60))
    h, m = divmod(mins, 60)
    if h and not m:
        return f"{h} год"
    return f"{h} год {m:02d} хв" if h else f"{m} хв"


def sched_hash(region, queue, now):
    """{дата: хеш графіка} для сьогодні й завтра (лише дати, для яких графік є)."""
    res = {}
    for offset in (0, 1):
        d = (now + timedelta(days=offset)).date().isoformat()
        day = slots(region, queue, d)
        if day:
            res[d] = hashlib.sha1(json.dumps(day, sort_keys=True).encode()).hexdigest()[:12]
    return res


def day_intervals(region, queue, date):
    """Список (початок, кінець, світла_нема) по даті або None, якщо графіка немає."""
    day = slots(region, queue, date.isoformat())
    if not day:
        return None
    res = []
    for t in sorted(day):
        h, m = map(int, t.split(":"))
        start = h * 60 + m
        off = day[t] == OFF
        if res and res[-1][2] == off and res[-1][1] == start:
            res[-1][1] = start + 30
        else:
            res.append([start, start + 30, off])
    return res


def hm(minutes):
    minutes %= 1440
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def span(a, b):
    return f"{hm(a)}–{'24:00' if b == 1440 else hm(b)}"


def until(dt):
    return "до опівночі" if dt.hour == 0 and dt.minute == 0 else f"до {dt:%H:%M}"


MONTHS = ["січ.", "лют.", "бер.", "квіт.", "трав.", "черв.", "лип.", "серп.", "вер.", "жовт.", "лист.", "груд."]


def ranges_text(iv):
    offs = [x for x in iv if x[2]]
    if not offs:
        return "🟢 відключень немає"
    return "🔴 " + " · ".join(f"{hm(a)}–{hm(b)}" for a, b, _ in offs)


def grid_card(region, queue, now, offset=0):
    """(текст, клавіатура): сітка 4×6 по годинах. Колір кнопки: зелена — світло, червона — нема, синя — зараз."""
    cpu = region["cpu"]
    cur, nxt = current_and_next(region, queue, now)
    if cur is None:
        status = "❔ Графіка поки немає"
    elif nxt is None:
        status = "🔴 <b>Світла немає</b>" if cur else "🟢 <b>Світло є</b>"
    elif cur:
        status = f"🔴 <b>Світла немає</b> · дадуть о <b>{nxt:%H:%M}</b> (через {fmt_delta(nxt - now)})"
    else:
        status = f"🟢 <b>Світло є</b> · вимкнуть о <b>{nxt:%H:%M}</b> (через {fmt_delta(nxt - now)})"

    days = []
    for o in (0, 1):
        d = (now + timedelta(days=o)).date()
        if slots(region, queue, d.isoformat()):
            days.append((o, d))
    if offset not in [o for o, _ in days]:
        offset = days[0][0] if days else 0
    d = (now + timedelta(days=offset)).date()
    day = slots(region, queue, d.isoformat()) or {}

    lines = [f"🔌 <b>{short_name(region)} · черга {queue}</b>", status]
    iv = day_intervals(region, queue, d)
    if iv:
        lines.append(f"\n<b>{'Сьогодні' if offset == 0 else 'Завтра'}:</b> {ranges_text(iv)}")

    kb = []
    if len(days) > 1:
        kb.append([{"text": ("• " if o == offset else "") + f"{dd.day} {MONTHS[dd.month - 1]}",
                    "callback_data": f"g:{cpu}:{queue}:{o}"} for o, dd in days])
    row = []
    for h in range(24):
        pair = [day.get(f"{h:02d}:00"), day.get(f"{h:02d}:30")]
        offn = sum(1 for x in pair if x == OFF)
        is_now = offset == 0 and h == now.hour
        if not day:
            emoji, style = "▫️", None
        elif offn == 2:
            emoji, style = "🔴", "danger"
        elif offn == 0:
            emoji, style = "🟢", "success"
        else:
            emoji, style = "🟠", None
        if is_now:
            style = "primary"
        btn = {"text": f"{'📍' if is_now else emoji}{h:02d}", "callback_data": "noop"}
        if style:
            btn["style"] = style
        row.append(btn)
        if len(row) == 6:
            kb.append(row)
            row = []
    return "\n".join(lines), kb


WIDGET_HTML = None


def widget_html():
    global WIDGET_HTML
    if WIDGET_HTML is None:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "widget.html"), encoding="utf-8") as f:
            WIDGET_HTML = f.read()
    return WIDGET_HTML


def widget_data(region, queue, now, title=None):
    """Стан віджета (chat_data, до 1 КБ): назва, зсув часового поясу, дати й по 48 символів на день:
    1 — світла немає, 0 — є, - — невідомо."""
    dates, strs = [], []
    for off in (0, 1):
        d = (now + timedelta(days=off)).date()
        day = slots(region, queue, d.isoformat())
        if not day:
            dates.append(None)
            strs.append(None)
            continue
        row = ""
        for i in range(48):
            v = day.get(f"{i // 2:02d}:{30 * (i % 2):02d}")
            row += "-" if v is None else ("1" if v == OFF else "0")
        dates.append(d.isoformat())
        strs.append(row)
    name = region["name_ua"].replace(" область", "")
    return json.dumps({"n": f"{title} · черга {queue}" if title else f"{name} · {queue}", "o": int(now.utcoffset().total_seconds() // 60),
                       "d": dates, "s": strs}, ensure_ascii=False, separators=(",", ":"))


def day_str(region, queue, date):
    """48 символів на добу: 1 — світла немає, 0 — є, - — невідомо; None, якщо графіка немає."""
    day = slots(region, queue, date)
    if not day:
        return None
    return "".join("-" if (v := day.get(f"{i // 2:02d}:{30 * (i % 2):02d}")) is None else ("1" if v == OFF else "0")
                   for i in range(48))


def row_to_slots(row):
    return {f"{i // 2:02d}:{30 * (i % 2):02d}": (OFF if ch == "1" else 1) for i, ch in enumerate(row) if ch != "-"}


# області, які джерело інколи не віддає зовсім: щоб вони не зникали зі списку
KNOWN_REGIONS = {"kiivska-oblast": "Київська область", "odeska-oblast": "Одеська область",
                 "dnipropetrovska-oblast": "Дніпропетровська область", "vinnitska-oblast": "Вінницька область"}
DEFAULT_QUEUES = [f"{a}.{b}" for a in range(1, 7) for b in (1, 2)]


def merge_cached(regions, state, now):
    """Джерело віддає «останнє повідомлення»: області то зникають, то з'являються (вчора були Київська,
    Одеська, Дніпропетровська — сьогодні їх немає). Тож тримаємо останній відомий графік кожної
    області й черги і підставляємо його, коли в свіжих даних області чи дати немає."""
    cache = state.setdefault("rcache", {})
    today = now.date().isoformat()
    for cpu, name in KNOWN_REGIONS.items():
        cache.setdefault(cpu, {"sched": {}, "name_ua": name, "seen": today})
    for cpu, region in regions.items():
        ent = cache.setdefault(cpu, {"sched": {}})
        ent.update(name_ua=region.get("name_ua", cpu), emergency=region.get("emergency", False), seen=today)
        for q, days in region.get("schedule", {}).items():
            for d in days:
                row = day_str(region, q, d)
                if row and d >= today:
                    ent["sched"].setdefault(q, {})[d] = row
    for cpu, ent in list(cache.items()):
        for q in list(ent["sched"]):
            ent["sched"][q] = {d: v for d, v in ent["sched"][q].items() if d >= today}
            if not ent["sched"][q]:
                del ent["sched"][q]
        if cpu not in KNOWN_REGIONS and ent.get("seen", today) < (now - timedelta(days=14)).date().isoformat():
            del cache[cpu]  # область давно не з'являлась — забуваємо
            continue
        region = regions.get(cpu)
        if region is None:
            region = regions[cpu] = {"cpu": cpu, "name_ua": ent["name_ua"], "emergency": False,
                                     "schedule": {}, "cached": True}
        sched = region.setdefault("schedule", {})
        for q, days in ent["sched"].items():
            for d, row in days.items():
                sched.setdefault(q, {}).setdefault(d, row_to_slots(row))
    return regions


def sanitize(regions, state, now):
    """Захист від збою джерела: обленерго не переписує минуле. Якщо «сьогоднішній» графік раптом
    відрізняється від останнього правильного в годинах, що вже минули, — це не зміна, а збій
    (так джерело поклало графік на завтра під сьогоднішню дату). Тоді лишаємо правильний сьогоднішній,
    а підозрілий, якщо завтрашнього ще немає, вважаємо завтрашнім."""
    good = state.setdefault("good", {})
    today = now.date().isoformat()
    tmr = (now + timedelta(days=1)).date().isoformat()
    past = max(0, (now.hour * 60 + now.minute - 60) // 30)  # пів годин, що точно минули (з запасом 1 год)
    watched = {(it["region"], it["queue"]) for sub in state.get("subs", {}).values() for it in sub.get("items", [])}
    fresh = {}
    for cpu, q in watched:
        region = regions.get(cpu)
        if not region:
            continue
        key = f"{cpu}|{q}"
        g = {d: v for d, v in good.get(key, {}).items() if d >= today}
        src_t, ok_t = day_str(region, q, today), g.get(today)
        if src_t and ok_t and src_t != ok_t and any(src_t[i] != ok_t[i] for i in range(past)):
            print(f"suspicious data: {cpu} {q} rewrites the past of {today} — keeping the last good schedule")
            sched = region.setdefault("schedule", {}).setdefault(q, {})
            if tmr not in sched:
                sched[tmr] = sched[today]
            sched[today] = row_to_slots(ok_t)
        for d in (today, tmr):
            v = day_str(region, q, d)
            if v:
                g[d] = v
        fresh[key] = g
    state["good"] = fresh
    return regions


def off_spans(row):
    out, s0 = [], None
    for i, ch in enumerate(row + "0"):
        if ch == "1" and s0 is None:
            s0 = i
        elif ch != "1" and s0 is not None:
            out.append((s0 * 30, i * 30))
            s0 = None
    return out


# ---------------------------------------------------------------- голос жаби

CHANGED_HEAD = ["Графік переписали", "Обленерго передумало", "Ква-тривога: новий графік",
                "Графік знову інший"]
TOMORROW_HEAD = ["Є графік на завтра", "Завтра — ось так", "Графік на завтра приплив"]
NIGHT_HEAD = ["За ніч графік змінився", "Вночі обленерго не спало"]
MORE_LIGHT = ["+{d} світла. Жаба танцює", "Світла більше на {d}. Неочікувано щедро",
              "+{d} світла. Хтось там нагорі подобрішав"]
LESS_LIGHT = ["Світла менше на {d}. Заряджай повербанки", "−{d} світла. Жаба сумно квакає",
              "Мінус {d} світла. Холодильник уже нервує"]
SAME_LIGHT = ["Стільки ж світла, просто в інший час", "Ті самі години, інше розташування. Як меблі переставили"]
OFF_SOON = ["заряджай усе, що квакає", "став чайник, поки можна", "час зарядити повербанк",
            "встигни довантажити серіал"]
ON_SOON = ["і все", "тримайся", "вже майже"]


def pick(xs, **kw):
    return random.choice(xs).format(**kw)


def span_changes(old, new):
    """Список людських фраз: що сталося з кожним вимкненням."""
    o, n = off_spans(old), off_spans(new)
    lines, used = [], set()
    for c, d in n:
        if (c, d) in o:
            used.add((c, d))
            continue
        ov = [(a, b) for a, b in o if a < d and c < b]
        used.update(ov)
        if len(ov) == 1:
            a, b = ov[0]
            ph = []
            if c != a:
                ph.append(f"вимкнуть {'пізніше' if c > a else 'раніше'} — о {hm(c)}, а не о {hm(a)}")
            if d != b:
                ph.append(f"дадуть {'раніше' if d < b else 'пізніше'} — "
                          f"{'опівночі' if d == 1440 else 'о ' + hm(d)}, а не {'опівночі' if b == 1440 else 'о ' + hm(b)}")
            lines += ph
        elif ov:
            lines.append(f"було {', '.join(span(a, b) for a, b in ov)} → стало {span(c, d)}")
        else:
            lines.append(f"нове вимкнення {span(c, d)}")
    for a, b in o:
        if (a, b) not in used and not any(a < d and c < b for c, d in n):
            lines.append(f"скасували вимкнення {span(a, b)}")
    return lines


def change_mask(old, new):
    return "".join("1" if x != y else "0" for x, y in zip(old, new)) if old and new else None


def change_text(it, region, queue, old_days, new_days, now):
    """Що саме змінилось у графіку черги — по пунктах, з коментарем жаби."""
    head = f"<b>{html_escape(disp(region, queue, it.get('title')))}</b>"
    parts = []
    for d in sorted(new_days):
        old, new = old_days.get(d), new_days[d]
        if not old or not new or old == new:
            continue
        when = "Сьогодні" if d == now.date().isoformat() else "Завтра"
        lines = span_changes(old, new) or ["змінились дрібниці"]
        diff = (old.count("1") - new.count("1")) * 30  # + більше світла
        note = (pick(MORE_LIGHT, d=fmt_delta(timedelta(minutes=diff))) if diff > 0 else
                pick(LESS_LIGHT, d=fmt_delta(timedelta(minutes=-diff))) if diff < 0 else pick(SAME_LIGHT))
        parts.append(f"{when}:\n" + "\n".join("• " + x for x in lines) + f"\n<i>{note}.</i>")
    return head + ("\n" + "\n".join(parts) if parts else "")


def status_line(region, queue, now):
    cur, nxt = current_and_next(region, queue, now)
    if cur is None:
        return "Графіка поки немає"
    st = "Світла немає" if cur else "Світло є"
    if nxt:
        return f"{st} {until(nxt)}"
    if not slots(region, queue, (now + timedelta(days=1)).date().isoformat()):
        return f"{st} до опівночі, далі графіка ще немає"
    return st


def widget_caption(region, queue, now, title=None, note=None, head=None):
    """Підпис під картинкою — коротко, без повтору того, що й так видно на картинці."""
    lines = [f"<b>{html_escape(head)}</b>"] if head else []
    lines.append(note or f"<b>{html_escape(disp(region, queue, title))}</b>\n{status_line(region, queue, now)}")
    return "\n\n".join(lines) if head and note else "\n".join(lines)


def tomorrow_text(region, queue, title, now):
    head = f"<b>{html_escape(disp(region, queue, title))}</b>"
    row = day_str(region, queue, (now + timedelta(days=1)).date().isoformat())
    spans = off_spans(row) if row else []
    if not spans:
        return head + "\nЗавтра без відключень. Ква!"
    tot = sum(b - a for a, b in spans)
    return head + f"\nЗавтра без світла {fmt_delta(timedelta(minutes=tot))}: " + ", ".join(span(a, b) for a, b in spans)


def send_widget(chat_id, region, queue, now, title=None, caption="", keyboard=None):
    params = {}
    if keyboard:
        params["reply_markup"] = {"inline_keyboard": keyboard}
    return tg("sendWidget", chat_id=chat_id, html=widget_html(), chat_data=widget_data(region, queue, now, title),
              caption=caption, parse_mode="HTML", **params)


WIDGET_OFF = False


def send_image_card(chat_id, region, queue, now, title=None, caption="", keyboard=None, marks=(None, None)):
    """Віджет-картинкою: те саме, що й widget.html, але PNG (віджети Telegram поки закриті для ботів)."""
    try:
        from render import render_card
        d = json.loads(widget_data(region, queue, now, title))
        png = render_card(d["n"], now, d["s"][0], d["s"][1], marks)
    except Exception as e:
        print(f"render failed: {e!r}")
        return {"ok": False, "description": f"render: {e!r}"}
    return send_photo(chat_id, png, caption, keyboard)


def send_grid_cards(chat_id, pairs, now, head="", sub=None, marks=None, notes=None, footer=True):
    """Картки графіка. Заголовок іде в підпис першої картки (одне повідомлення, а не два),
    під останньою — кнопки, а для /now ще й рядок про сповіщення."""
    global WIDGET_OFF
    r = None
    for n, (region, queue) in enumerate(pairs):
        title = item_title(sub, region, queue)
        key = (region.get("cpu"), queue)
        last = sub is not None and n == len(pairs) - 1
        cap = widget_caption(region, queue, now, title, (notes or {}).get(key), head if n == 0 else None)
        if last and footer:
            cap += "\n\n<i>" + short_summary(sub) + "</i>"
        kb = card_keyboard() if last else None
        r = {"ok": False} if WIDGET_OFF else send_widget(chat_id, region, queue, now, title, cap, kb)
        if "WIDGET_NOT_ALLOWED" in str(r.get("description")):
            WIDGET_OFF = True  # Telegram закрив віджети для ботів — більше не пробуємо до перезапуску
        if not r.get("ok") and r.get("error_code") != 403:
            if r.get("description"):
                print(f"sendWidget failed: {r.get('error_code')} {r.get('description')}")
            mk = (marks or {}).get(key) or {}
            r = send_image_card(chat_id, region, queue, now, title, cap, kb,
                                tuple(mk.get((now + timedelta(days=o)).date().isoformat()) for o in (0, 1)))
            if not r.get("ok"):  # картинка не вийшла — кнопкова сітка
                if n == 0 and head:
                    send(chat_id, f"<b>{html_escape(head)}</b>")
                text, gkb = grid_card(region, queue, now)
                r = send(chat_id, text, gkb)
    return r


# ---------------------------------------------------------------- підписки

def get_sub(subs, chat_id):
    sub = subs.get(chat_id)
    if sub is None:
        sub = subs[chat_id] = {"active": True, "items": []}
    if "items" not in sub:  # міграція зі старого формату (одна черга)
        old = sub
        sub = subs[chat_id] = {"active": old.get("active", True), "items": []}
        if old.get("region"):
            sub["items"].append({"region": old["region"], "queue": old["queue"],
                                 "hash": {}, "notified": old.get("notified", [])})
    return sub


def find_item(sub, cpu, queue):
    for i, it in enumerate(sub["items"]):
        if it["region"] == cpu and it["queue"] == queue:
            return i
    return None


def item_title(sub, region, queue):
    if not sub:
        return None
    i = find_item(sub, region.get("cpu"), queue)
    return sub["items"][i].get("title") if i is not None else None


def valid_pairs(sub, regions):
    return [(regions[it["region"]], it["queue"]) for it in sub["items"] if it["region"] in regions]


def rich_periods(iv, now_min=None):
    """Таблиця-розклад: періоди доби зі світлом (💡) і без (🕯), поточний — жирним."""
    out = "<table compact>"
    for a, b, off in iv:
        dur = fmt_delta(timedelta(minutes=b - a))
        cells = ["🕯" if off else "💡", f"{hm(a)} – {hm(b)}", dur]
        cur = now_min is not None and a <= now_min < b
        if cur:
            cells = [cells[0], f"<b>{cells[1]}</b>", f"<b>{dur} · зараз</b>"]
        out += (f"<tr><td align='center'>{cells[0]}</td><td align='left'>{cells[1]}</td>"
                f"<td align='right'>{cells[2]}</td></tr>")
    return out + "</table>"


def rich_html(region, queue, now):
    cur, nxt = current_and_next(region, queue, now)
    head = f"<p>{html_escape(short_name(region))} · черга {html_escape(queue)}</p>"
    if cur is None:
        top = "<h2>Графіка немає</h2>"
    elif nxt is None:
        top = f"<h2>{'Світла немає' if cur else 'Світло є'}</h2><p>До кінця графіка без змін</p>"
    else:
        when = "опівночі" if nxt.hour == 0 and nxt.minute == 0 else \
            ("завтра о " if nxt.date() != now.date() else "о ") + f"{nxt:%H:%M}"
        top = (f"<h2>{'Світло буде' if cur else 'Світло вимкнуть'} {when}</h2>"
               f"<p>Зараз {'світла немає' if cur else 'світло є'} · ще {fmt_delta(nxt - now)}</p>")
    body = ""
    for off in (0, 1):
        d = (now + timedelta(days=off)).date()
        day = slots(region, queue, d.isoformat())
        if not day:
            continue
        iv = day_intervals(region, queue, d) or []
        total = sum(b - a for a, b, o in iv if o)
        summary = f"без світла {fmt_delta(timedelta(minutes=total))}" if total else "світло весь день"
        block = rich_periods(iv, now.hour * 60 + now.minute if off == 0 else None)
        if off == 0:
            body += f"<p>Сьогодні · {summary}</p>" + block
        else:
            body += f"<details><summary>Завтра, {d.day} {MONTHS[d.month - 1]} · {summary}</summary>{block}</details>"
    return head + top + body


def send_rich(chat_id, region, queue, now):
    return tg("sendRichMessage", chat_id=chat_id, rich_message={"html": rich_html(region, queue, now)})


def widget_test(chat_id, sub, regions, now):
    """Діагностика: шлемо віджети від найпростішого до нашого і звітуємо, що пройшло."""
    pairs = valid_pairs(sub, regions)
    full = widget_html()
    data = widget_data(*pairs[0], now) if pairs else None
    cases = [
        ("мінімальний", {"html": "<p>Ква</p>"}),
        ("мінімальний + підпис", {"html": "<p>Ква</p>", "caption": "тест"}),
        ("мінімальний + protect_content", {"html": "<p>Ква</p>", "protect_content": "true"}),
        ("наш без даних", {"html": full}),
    ]
    if data:
        cases.append(("наш з даними", {"html": full, "chat_data": data}))
    report = []
    for name, params in cases:
        r = tg("sendWidget", chat_id=chat_id, **params)
        report.append(f"{name}: " + ("ok" if r.get("ok") else f"{r.get('error_code')} {r.get('description', '')}"))
    me = tg("getMe")
    report.append(f"getMe: {json.dumps(me.get('result', me), ensure_ascii=False)[:600]}")
    print("widgettest:", report)
    return send(chat_id, "<b>Тест віджетів</b>\n" + "\n".join(html_escape(x) for x in report))


def send_cards(chat_id, sub, regions, now, caption=""):
    pairs = valid_pairs(sub, regions)
    if not pairs:
        return send(chat_id, "Спершу обери чергу — /start")
    return send_grid_cards(chat_id, pairs, now, caption, sub)  # caption — простий текст-заголовок


# ---------------------------------------------------------------- клавіатури й тексти

UA_ABC = "абвгґдеєжзиіїйклмнопрстуфхцчшщьюя"


def ua_key(text):
    return [UA_ABC.find(ch) if ch in UA_ABC else 100 + ord(ch) for ch in text.lower()]


def region_keyboard(regions, sub):
    mine = {it["region"] for it in sub["items"]}
    btns = [{"text": ("✓ " if cpu in mine else "") + short_name(r), "callback_data": f"r:{cpu}"}
            for cpu, r in sorted(regions.items(), key=lambda x: ua_key(short_name(x[1])))]
    rows = [btns[i:i + 2] for i in range(0, len(btns), 2)]
    rows.append([{"text": "Готово", "callback_data": "done", "style": "primary"}])
    return rows


def queue_keyboard(cpu, region, sub):
    qs = sorted(region.get("schedule", {}).keys() or DEFAULT_QUEUES, key=lambda q: [int(x) for x in q.split(".")])
    btns = [{"text": ("✓ " if find_item(sub, cpu, q) is not None else "") + q,
             "callback_data": f"t:{cpu}:{q}"} for q in qs]
    rows = [btns[i:i + 4] for i in range(0, len(btns), 4)]
    rows.append([{"text": "← Інша область", "callback_data": "regions"},
                 {"text": "Готово", "callback_data": "done", "style": "primary"}])
    return rows


def item_name(it, regions):
    if it["region"] not in regions:
        return f"{it.get('title') or it['region']}, {it['queue']}"
    return disp(regions[it["region"]], it["queue"], it.get("title"))


def my_text(sub, regions, hint=True):
    if not sub["items"]:
        return "Поки ти ні за чим не стежиш.\nДодай чергу — і я квакну перед кожним вимкненням."
    lines = "\n".join(html_escape(item_name(it, regions)) for it in sub["items"])
    muted = "" if sub.get("active", True) else "\n\nЗараз мовчу. /start — і знову квакатиму."
    tail = "\n\nТисни на чергу, щоб дати їй назву — «Дім», «Робота», «Батьки». ✕ — прибрати." if hint else ""
    return "<b>Твої черги</b>\n" + lines + muted + tail


def my_keyboard(sub, regions):
    rows = [[{"text": item_name(it, regions), "callback_data": f"n:{i}"},
             {"text": "✕", "callback_data": f"d:{i}"}]
            for i, it in enumerate(sub["items"])]
    rows.append([{"text": "+ Додати чергу", "callback_data": "regions"},
                 {"text": "Сповіщення", "callback_data": "settings"}])
    if sub["items"]:
        rows.append([{"text": "Показати графік", "callback_data": "done", "style": "primary"}])
    return rows


# ---------------------------------------------------------------- налаштування сповіщень

LEADS = [0, 5, 10, 15, 30, 60, 120]   # 0 — у момент зміни
MORNING = [6, 7, 8, 9]
CFG_KEYS = {"off": "Перед вимкненням", "on": "Перед увімкненням",
            "chg": "Зміни графіка", "tmr": "Графік на завтра"}
NIGHT_MODES = {"off": "Як удень", "silent": "Без звуку", "mute": "Не писати"}


def cfg(sub):
    c = sub.setdefault("cfg", {})
    for k in ("off", "on", "chg", "tmr"):
        c.setdefault(k, True)
    c.setdefault("leads", [LEAD_MIN])
    c.setdefault("morning", None)
    if "nmode" not in c:  # міграція: раніше було просто «вночі без звуку» так/ні
        c["nmode"] = "silent" if c.pop("night", True) else "off"
    c.setdefault("nfrom", 23 * 60)
    c.setdefault("nto", 7 * 60)
    return c


def is_night(c, now):
    a, b, m = c["nfrom"], c["nto"], now.hour * 60 + now.minute
    if c["nmode"] == "off" or a == b:
        return False
    return a <= m < b if a < b else (m >= a or m < b)


def night_span(c):
    return f"{hm(c['nfrom'])}–{hm(c['nto'])}"


def night_line(c):
    if c["nmode"] == "silent":
        return f"Вночі ({night_span(c)}) — без звуку."
    if c["nmode"] == "mute":
        return f"Вночі ({night_span(c)}) мовчу. Що змінилось у графіку — покажу, коли прокинешся."
    return "Вночі пишу так само, як удень."


def lead_label(m):
    return "у момент" if m == 0 else (f"{m // 60} год" if m >= 60 else f"{m} хв")


def join_and(xs):
    return xs[0] if len(xs) == 1 else ", ".join(xs[:-1]) + " і " + xs[-1]


def settings_summary(sub):
    c = cfg(sub)
    what = [w for k, w in (("off", "вимкнення"), ("on", "увімкнення")) if c[k]]
    leads = sorted(c["leads"], reverse=True)
    if what and leads:
        before = [("за " + lead_label(m)) if m else "у момент зміни" for m in leads]
        line = f"Про {' й '.join(what)} квакну {join_and(before)}."
    else:
        line = "Про вимкнення й увімкнення мовчу."
    extra = [w for k, w in (("chg", "коли графік переписують"), ("tmr", "коли з'являється графік на завтра"))
             if c[k]]
    if extra:
        line += "\nЩе скажу, " + " і ".join(extra) + "."
    if c["morning"] is not None:
        line += f"\nЩоранку о {c['morning']:02d}:00 — графік на день."
    line += "\n" + night_line(c)
    if not sub.get("active", True):
        line += "\n\nЗараз я на паузі."
    return line


def settings_text(sub):
    return "<b>Сповіщення</b>\n" + settings_summary(sub)


def settings_keyboard(sub):
    c = cfg(sub)

    def btn(text, on, data):
        b = {"text": ("✓ " if on else "") + text, "callback_data": data}
        if on:
            b["style"] = "success"
        return b

    def tog(k):
        return btn(CFG_KEYS[k], c[k], f"s:k:{k}")

    chips = [btn(lead_label(m), m in c["leads"], f"s:l:{m}") for m in LEADS]
    return [[tog("off"), tog("on")],
            [{"text": "За скільки попередити · можна кілька", "callback_data": "noop"}],
            chips[:4], chips[4:],
            [tog("chg"), tog("tmr")],
            [{"text": "Графік щоранку", "callback_data": "noop"}],
            [btn("Ні", c["morning"] is None, "s:m:-")]
            + [btn(f"{h}:00", c["morning"] == h, f"s:m:{h}") for h in MORNING],
            [{"text": "Ніч: " + (NIGHT_MODES[c["nmode"]].lower() + " · " + night_span(c)
                                 if c["nmode"] != "off" else "як удень") + "  ›",
              "callback_data": "s:night"}],
            [{"text": "Мої черги", "callback_data": "my"},
             {"text": "Пауза" if sub.get("active", True) else "Увімкнути", "callback_data": "s:p"}]]


def short_summary(sub):
    """Один рядок під графіком: коли квакну."""
    c = cfg(sub)
    if not sub.get("active", True):
        return "Зараз мовчу"
    obj = {(True, True): "зміни світла", (True, False): "вимкнення", (False, True): "увімкнення"}.get(
        (c["off"], c["on"]))
    times = [lead_label(m) for m in sorted(c["leads"], reverse=True) if m]
    if not obj or not c["leads"]:
        line = "Про світло не квакаю"
    elif times:
        line = f"Квакну за {join_and(times)} до {obj}" + (" і в момент" if 0 in c["leads"] else "")
    else:
        line = f"Квакну в момент {obj}"
    if line.startswith("Квакну") and c["nmode"] != "off":
        line += f" · {night_span(c)} " + ("тихо" if c["nmode"] == "silent" else "мовчу")
    return line


def card_keyboard():
    return [[{"text": "Оновити", "callback_data": "now"},
             {"text": "Мої черги", "callback_data": "my"},
             {"text": "Сповіщення", "callback_data": "settings"}]]


def night_text(sub):
    c = cfg(sub)
    return ("<b>Ніч</b>\n" + night_line(c) + "\n\n"
            "<i>Без звуку</i> — повідомлення приходять, але телефон мовчить.\n"
            "<i>Не писати</i> — попередження пропускаю, а зміни графіка надішлю після ночі.")


def night_keyboard(sub):
    c = cfg(sub)

    def btn(text, on, data):
        b = {"text": ("✓ " if on else "") + text, "callback_data": data}
        if on:
            b["style"] = "success"
        return b

    rows = [[btn(t, c["nmode"] == k, f"s:nm:{k}") for k, t in NIGHT_MODES.items()]]
    if c["nmode"] != "off":
        for key, name in (("nfrom", "З"), ("nto", "До")):
            rows.append([{"text": "−1 год", "callback_data": f"s:nt:{key}:-60"},
                         {"text": "−30", "callback_data": f"s:nt:{key}:-30"},
                         {"text": f"{name} {hm(c[key])}", "callback_data": "noop"},
                         {"text": "+30", "callback_data": f"s:nt:{key}:30"},
                         {"text": "+1 год", "callback_data": f"s:nt:{key}:60"}])
    rows.append([{"text": "‹ Назад", "callback_data": "s:back"}])
    return rows


def help_text(sub):
    return ("/now — графік\n"
            "/my — мої черги й назви для них\n"
            "/settings — коли й про що квакати\n"
            "/stop — помовчати\n\n" + settings_summary(sub))


COMMANDS = [{"command": "now", "description": "Графік"},
            {"command": "my", "description": "Мої черги"},
            {"command": "settings", "description": "Сповіщення"},
            {"command": "stop", "description": "Помовчати"}]


def admin_menu(chat_id):
    """Команду /stats бачить у меню лише адмінський чат."""
    return tg("setMyCommands", commands=COMMANDS + [{"command": "stats", "description": "Хто користується"}],
       scope={"type": "chat", "chat_id": int(chat_id)})


def setup_bot(state=None):
    """Меню команд і опис бота — дешево, тож просто ставимо на кожному запуску."""
    tg("setMyCommands", commands=COMMANDS)
    print(f"admin chat configured: {'yes' if ADMIN_CHAT.lstrip('-').isdigit() else ('invalid' if ADMIN_CHAT else 'no')}")
    if ADMIN_CHAT:
        r = admin_menu(ADMIN_CHAT)
        if not r.get("ok"):
            print(f"admin menu failed: {r.get('description')}")
    tg("setMyShortDescription", short_description="Квакну, коли зникне й повернеться світло.")
    tg("setMyDescription", description="Електрожаба сидить на стовпі й знає графіки відключень. "
                                       "Обери чергу — і я попереджу перед кожною зміною.")


def new_commit_deployed():
    """True, якщо в main з'явився новіший коміт, ніж той, з якого запущено бота (тоді завершуємось,
    і наступний запуск підхоплює свіжий код)."""
    repo, sha, token = os.environ.get("GITHUB_REPOSITORY"), os.environ.get("GITHUB_SHA"), os.environ.get("GITHUB_TOKEN")
    if not (repo and sha):
        return False
    req = urllib.request.Request(f"https://api.github.com/repos/{repo}/commits/main",
                                 headers={"Accept": "application/vnd.github.sha",
                                          **({"Authorization": f"Bearer {token}"} if token else {})})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            latest = r.read().decode().strip()
        return bool(latest) and latest != sha
    except Exception as e:
        print(f"commit check failed: {e!r}")
        return False


def dispatch_next():
    """Ставить у чергу наступний запуск workflow. Розклад GitHub (cron) може мовчати годинами,
    тож бот сам передає зміну: новий запуск чекає в черзі (concurrency) і стартує, щойно цей закінчиться."""
    repo, token = os.environ.get("GITHUB_REPOSITORY"), os.environ.get("GITHUB_TOKEN")
    if not (repo and token):
        return
    req = urllib.request.Request(
        f"https://api.github.com/repos/{repo}/actions/workflows/bot.yml/dispatches",
        data=json.dumps({"ref": "main"}).encode(), method="POST",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                 "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            print(f"next run queued: {r.status}")
    except Exception as e:
        print(f"dispatch failed: {e!r}")


# ---------------------------------------------------------------- обробка повідомлень

def handle_updates(state, regions, now, wait=0):
    params = {"timeout": wait, "allowed_updates": ["message", "callback_query"]}
    if state.get("offset"):
        params["offset"] = state["offset"]
    resp = tg("getUpdates", **params)
    if not resp.get("ok"):
        if wait:
            time.sleep(3)  # не крутити цикл впритул при збої мережі
        return
    subs = state.setdefault("subs", {})
    for upd in resp.get("result", []):
        state["offset"] = upd["update_id"] + 1
        try:
            if "callback_query" in upd:
                handle_callback(upd["callback_query"], subs, regions, now)
            elif "message" in upd:
                handle_message(upd["message"], subs, regions, now)
        except Exception as e:  # одне погане повідомлення не має валити весь запуск
            print(f"update {upd.get('update_id')} failed: {e!r}")


def remember(sub, user, now):
    """Ім'я й час останньої активності — лише для /stats адміна, у логи не потрапляє."""
    if user:
        sub["who"] = {"name": " ".join(x for x in (user.get("first_name"), user.get("last_name")) if x),
                      "user": user.get("username") or ""}
    sub["seen"] = now.isoformat(timespec="minutes")


def ago(iso, now):
    if not iso:
        return "давно"
    try:
        m = int((now - datetime.fromisoformat(iso)).total_seconds() // 60)
    except ValueError:
        return "давно"
    if m < 2:
        return "щойно"
    if m < 60:
        return f"{m} хв тому"
    if m < 48 * 60:
        return f"{m // 60} год тому"
    return f"{m // 1440} дн тому"


def stats_text(subs, regions, now):
    people = [(cid, s) for cid, s in subs.items() if s.get("items") or s.get("who")]
    people.sort(key=lambda x: x[1].get("seen") or "", reverse=True)
    active = sum(1 for _, s in people if s.get("active", True) and s.get("items"))
    out = [f"<b>Люди · {len(people)}</b>", f"активні {active} · на паузі чи без черг {len(people) - active}", ""]
    popular = {}
    for n, (cid, s) in enumerate(people, 1):
        who = s.get("who") or {}
        name = html_escape(who.get("name") or "без імені")
        if who.get("user"):
            name += f" @{html_escape(who['user'])}"
        flag = "" if s.get("active", True) else " · пауза"
        out.append(f"{n}. <b>{name}</b> — {ago(s.get('seen'), now)}{flag}")
        for it in s.get("items", []):
            out.append("    " + html_escape(item_name(it, regions)))
            key = item_name({"region": it["region"], "queue": it["queue"]}, regions)
            popular[key] = popular.get(key, 0) + 1
        if s.get("items"):
            out.append("    <i>" + html_escape(short_summary(s)) + "</i>")
    if popular:
        out += ["", "<b>Черги</b>"] + [f"{k} — {v}" for k, v in sorted(popular.items(), key=lambda x: -x[1])[:8]]
    return "\n".join(out)


def handle_message(msg, subs, regions, now):
    chat_id = str(msg["chat"]["id"])
    text = (msg.get("text") or "").strip().split("@")[0].lower()
    sub = get_sub(subs, chat_id)
    remember(sub, msg.get("from"), now)

    raw = (msg.get("text") or "").strip()
    if text == "/id":  # не в меню; кожен бачить лише свій номер
        send(chat_id, f"Твій chat_id: <code>{chat_id}</code>")
        return
    if text == "/stats" and ADMIN_CHAT and chat_id == ADMIN_CHAT:
        send(chat_id, stats_text(subs, regions, now))
        return
    rn = sub.pop("rename", None)
    ri = find_item(sub, *rn) if rn else None
    if ri is not None and raw and not raw.startswith("/"):
        it = sub["items"][ri]
        name = " ".join(raw.split())[:MAX_TITLE]
        if name in ("-", "—"):
            it.pop("title", None)
            send(chat_id, "Прибрала назву.\n\n" + my_text(sub, regions), my_keyboard(sub, regions))
        else:
            it["title"] = name
            send(chat_id, f"Тепер це <b>{html_escape(disp(regions.get(it['region'], {}), it['queue'], name))}</b>"
                          "\n\n" + my_text(sub, regions), my_keyboard(sub, regions))
        return

    if text == "/start":
        sub["active"] = True
        if sub["items"]:
            send(chat_id, "Ква, я тут.\n\n" + my_text(sub, regions), my_keyboard(sub, regions))
        elif DEFAULT_REGION in regions:
            send(chat_id,
                 "Ква. Я <b>Електрожаба</b> — сиджу на стовпі й знаю, коли буде світло.\n\n"
                 f"<b>{regions[DEFAULT_REGION]['name_ua']}</b>\n"
                 "Обери свою чергу. Можна кілька, і з різних областей.",
                 queue_keyboard(DEFAULT_REGION, regions[DEFAULT_REGION], sub))
        else:
            send(chat_id, "Яка область?", region_keyboard(regions, sub))
    elif text in ("/settings", "/налаштування", "/notify"):
        send(chat_id, settings_text(sub), settings_keyboard(sub))
    elif text in ("/my", "/queue", "/черги"):
        send(chat_id, my_text(sub, regions), my_keyboard(sub, regions))
    elif text == "/stop":
        sub["active"] = False
        send(chat_id, "Мовчу. /start — і я знову на зв'язку.")
    elif text == "/rich":
        pairs = valid_pairs(sub, regions)
        if not pairs:
            send(chat_id, "Спершу обери чергу — /start")
        for region, queue in pairs:
            r = send_rich(chat_id, region, queue, now)
            if not r.get("ok"):
                send(chat_id, "Rich message не пройшов: " + html_escape(str(r.get("description"))))
    elif text == "/widgettest":
        widget_test(chat_id, sub, regions, now)
    elif text in ("/now", "/графік", "/today"):
        send_cards(chat_id, sub, regions, now)
    else:
        send(chat_id, help_text(sub))


def handle_callback(cq, subs, regions, now):
    chat_id = str(cq["message"]["chat"]["id"])
    mid = cq["message"]["message_id"]
    data = cq.get("data", "")
    sub = get_sub(subs, chat_id)
    remember(sub, cq.get("from"), now)
    toast = None

    if data == "noop":
        pass
    elif data.startswith("g:"):
        _, cpu, queue, off = data.split(":", 3)
        if cpu in regions:
            text, kb = grid_card(regions[cpu], queue, now, int(off))
            edit(chat_id, mid, kb, text)
    elif data == "now":
        send_cards(chat_id, sub, regions, now)
    elif data == "settings":
        send(chat_id, settings_text(sub), settings_keyboard(sub))
    elif data == "my":
        send(chat_id, my_text(sub, regions), my_keyboard(sub, regions))
    elif data.startswith("s:"):
        c = cfg(sub)
        kind, _, val = data[2:].partition(":")
        if kind == "k" and val in CFG_KEYS:
            c[val] = not c[val]
        elif kind == "l" and val.isdigit() and int(val) in LEADS:
            c["leads"] = sorted(set(c["leads"]) ^ {int(val)})
        elif kind == "m":
            c["morning"] = int(val) if val.isdigit() else None
        elif kind == "p":
            sub["active"] = not sub.get("active", True)
            toast = "Квакатиму" if sub["active"] else "Мовчу, поки не ввімкнеш"
        elif kind == "nm" and val in NIGHT_MODES:
            c["nmode"] = val
        elif kind == "nt":
            key, _, d = val.partition(":")
            if key in ("nfrom", "nto") and d.lstrip("-").isdigit():
                c[key] = (c[key] + int(d)) % 1440
        if kind in ("night", "nm", "nt"):
            edit(chat_id, mid, night_keyboard(sub), night_text(sub))
        else:
            edit(chat_id, mid, settings_keyboard(sub), settings_text(sub))
    elif data == "regions":
        edit(chat_id, mid, region_keyboard(regions, sub), "Яка область?")
    elif data.startswith("r:"):
        cpu = data[2:]
        if cpu in regions:
            empty = not regions[cpu].get("schedule")
            edit(chat_id, mid, queue_keyboard(cpu, regions[cpu], sub),
                 f"<b>{regions[cpu]['name_ua']}</b>\n" + (
                     "Графіка зараз немає в джерелі. Обери чергу — квакну, щойно з'явиться." if empty
                     else "Обери черги — можна кілька."))
    elif data.startswith("t:"):
        _, cpu, queue = data.split(":", 2)
        if cpu in regions:
            i = find_item(sub, cpu, queue)
            if i is not None:
                sub["items"].pop(i)
                toast = f"Більше не стежу за {queue}"
            elif len(sub["items"]) >= MAX_ITEMS:
                toast = f"Більше {MAX_ITEMS} не втримаю"
            else:
                sub["items"].append({"region": cpu, "queue": queue,
                                     "hash": sched_hash(regions[cpu], queue, now), "notified": []})
                sub["active"] = True
                toast = f"Стежу за {queue}"
            edit(chat_id, mid, queue_keyboard(cpu, regions[cpu], sub))
    elif data.startswith("n:"):
        i = int(data[2:])
        if 0 <= i < len(sub["items"]):
            it = sub["items"][i]
            sub["rename"] = [it["region"], it["queue"]]
            where = short_name(regions[it["region"]]) if it["region"] in regions else it["region"]
            cur = f"Зараз: «{html_escape(it['title'])}». " if it.get("title") else ""
            send(chat_id, f"Як назвати чергу <b>{it['queue']}</b> ({where})?\n"
                          f"{cur}Напиши назву: «Дім», «Робота», «Батьки»… Номер черги я лишу поруч.\n"
                          "«-» — прибрати назву.")
    elif data.startswith("d:"):
        i = int(data[2:])
        if 0 <= i < len(sub["items"]):
            sub["items"].pop(i)
            toast = "Прибрала"
        edit(chat_id, mid, my_keyboard(sub, regions), my_text(sub, regions))
    elif data == "done":
        if sub["items"]:
            edit(chat_id, mid, [], my_text(sub, regions, hint=False))
            send_cards(chat_id, sub, regions, now, "Готово. Квакну перед кожною зміною.")
        else:
            toast = "Спершу обери чергу"

    params = {"callback_query_id": cq["id"]}
    if toast:
        params["text"] = toast
    tg("answerCallbackQuery", **params)


# ---------------------------------------------------------------- сповіщення

def warn_text(it, region, queue, cur, nxt, now, lead):
    head = f"<b>{html_escape(disp(region, queue, it.get('title')))}</b>\n"
    if lead == 0 and nxt - now <= timedelta(minutes=2):
        return head + (f"{nxt:%H:%M} — за графіком дають світло. Перевір, чи вже є." if cur
                       else f"{nxt:%H:%M} — за графіком світло вимикають. Тримайся.")
    if cur:
        return head + f"О {nxt:%H:%M} дадуть світло. Ще {fmt_delta(nxt - now)} — {pick(ON_SOON)}."
    return head + f"О {nxt:%H:%M} світло вимкнуть. Лишилось {fmt_delta(nxt - now)} — {pick(OFF_SOON)}."


def notify(state, regions, now):
    global SILENT
    today = now.date().isoformat()
    for chat_id in list(state.get("subs", {})):
        sub = get_sub(state["subs"], chat_id)
        if not sub.get("active", True):
            continue
        c = cfg(sub)
        night = is_night(c, now)
        muted = night and c["nmode"] == "mute"
        changed_pairs, appeared_pairs, warnings, diffs, marks = [], [], [], {}, {}
        for it in sub["items"]:
            if it["region"] not in regions:
                continue
            region, queue = regions[it["region"]], it["queue"]
            # 1) графік змінився або з'явився графік на завтра (хеш оновлюємо завжди)
            h = sched_hash(region, queue, now)
            old = it.get("hash") if isinstance(it.get("hash"), dict) else {}
            old_days = it.get("days") or {}
            new_days = {d: day_str(region, queue, d) for d in h}
            it["days"] = new_days
            if any(d in old and old[d] != v for d, v in h.items()):
                if c["chg"]:
                    changed_pairs.append((region, queue))
                    diffs[(it["region"], queue)] = change_text(it, region, queue, old_days, new_days, now)
                    marks[(it["region"], queue)] = {d: change_mask(old_days.get(d), v) for d, v in new_days.items()}
            elif old and any(d not in old for d in h if d > today):
                if c["tmr"]:
                    appeared_pairs.append((region, queue))
            it["hash"] = h
            if muted:
                continue  # вночі в режимі «не писати» попередження пропускаємо

            # 2) попередження перед зміною: кожен обраний час — окремо; якщо кілька «проспали» —
            #    одне повідомлення, а не пачка
            cur, nxt = current_and_next(region, queue, now)
            if cur is None or nxt is None or not c["on" if cur else "off"]:
                continue
            left = nxt - now
            due = [m for m in c["leads"]
                   if timedelta(0) < left <= timedelta(minutes=m + 1.5)
                   and f"{nxt.isoformat()}|{m}" not in it["notified"] and nxt.isoformat() not in it["notified"]]
            if due:
                warnings.append(warn_text(it, region, queue, cur, nxt, now, min(due)))
                it["notified"] = (it["notified"] + [f"{nxt.isoformat()}|{m}" for m in due])[-40:]

        morning = (c["morning"] is not None and now.hour == c["morning"]
                   and sub.get("morning_sent") != today and sub["items"])
        # «не писати»: зміни графіка відкладаємо до кінця ночі
        if muted:
            pend = sub.setdefault("pending", [])
            for region, queue in changed_pairs + appeared_pairs:
                if [region["cpu"], queue] not in pend:
                    pend.append([region["cpu"], queue])
            changed_pairs, appeared_pairs = [], []
        night_news = []
        if not muted and sub.get("pending"):
            night_news = [(regions[cpu], q) for cpu, q in sub.pop("pending") if cpu in regions
                          and (regions[cpu], q) not in changed_pairs + appeared_pairs]
        try:
            SILENT = night and c["nmode"] == "silent"
            results = []
            if night_news:
                results.append(send_grid_cards(chat_id, night_news, now, pick(NIGHT_HEAD), sub, footer=False))
            if warnings:
                results.append(send(chat_id, "\n\n".join(warnings)))
            if changed_pairs:
                results.append(send_grid_cards(chat_id, changed_pairs, now, pick(CHANGED_HEAD), sub, marks,
                                               diffs, footer=False))
            if appeared_pairs:
                notes = {(r_["cpu"], q): tomorrow_text(r_, q, item_title(sub, r_, q), now) for r_, q in appeared_pairs}
                results.append(send_grid_cards(chat_id, appeared_pairs, now, pick(TOMORROW_HEAD), sub,
                                               notes=notes, footer=False))
            if morning:
                sub["morning_sent"] = today
                results.append(send_cards(chat_id, sub, regions, now, "Ква, ранок. Ось що сьогодні зі світлом."))
            if any(r and r.get("error_code") == 403 for r in results):  # бота заблокували
                sub["active"] = False
        except Exception as e:
            print(f"notify failed: {e!r}")  # без chat_id: логи публічні
        finally:
            SILENT = False


# ---------------------------------------------------------------- main

def _fernet():
    """Стан (хто підписаний, імена) шифруємо ключем із токена бота: кеш Actions публічного
    репозиторію не має бути читабельним навіть для чужого workflow."""
    if not TOKEN:
        return None
    import base64
    from cryptography.fernet import Fernet
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(b"svitlo-state:" + TOKEN.encode()).digest()))


def load_state():
    try:
        with open(STATE_FILE, "rb") as f:
            raw = f.read()
    except FileNotFoundError:
        return {}
    f = _fernet()
    if f and not raw.lstrip().startswith(b"{"):
        try:
            raw = f.decrypt(raw)
        except Exception as e:
            print(f"state decrypt failed: {e!r}")
            return {}
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return {}


def save_state(state):
    data = json.dumps(state, ensure_ascii=False, indent=1).encode()
    f = _fernet()
    if f:
        data = f.encrypt(data)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "wb") as fh:
        fh.write(data)
    os.replace(tmp, STATE_FILE)


def main():
    state = load_state()

    fixed_now = None
    if len(sys.argv) > 2 and sys.argv[1] == "--now":  # для тестів: --now 2026-12-07T19:40
        fixed_now = datetime.fromisoformat(sys.argv[2]).replace(tzinfo=TZ)
    now = fixed_now or datetime.now(TZ)

    regions = sanitize(merge_cached(load_data(), state, now), state, now)
    loop_min = int(os.environ.get("LOOP_MINUTES", "0"))
    if loop_min and TOKEN and not fixed_now:
        # довгий режим: слухаємо Telegram у реальному часі (long polling)
        deadline = time.time() + loop_min * 60
        last_notify = last_data = last_check = time.time()
        setup_bot(state)
        notify(state, regions, datetime.now(TZ))
        dispatch_next()  # після першого успішного кола: якщо код падає на старті, ланцюжок не крутиться
        while time.time() < deadline:
            handle_updates(state, regions, datetime.now(TZ), wait=25)
            save_state(state)
            if time.time() - last_data > 300:
                try:
                    t = datetime.now(TZ)
                    regions = sanitize(merge_cached(load_data(), state, t), state, t)
                except Exception as e:
                    print(f"load_data failed: {e!r}")
                last_data = time.time()
            if time.time() - last_check > 120:
                last_check = time.time()
                if new_commit_deployed():
                    print("new commit in main — exiting so the next run picks it up")
                    break
            if time.time() - last_notify > 60:
                notify(state, regions, datetime.now(TZ))
                save_state(state)
                last_notify = time.time()
    else:
        handle_updates(state, regions, now)
        notify(state, regions, now)

    save_state(state)
    subs = state.get("subs", {}).values()
    active = sum(1 for s in subs if s.get("active", True) and s.get("items"))
    print(f"ok: {active} active subscribers")


if __name__ == "__main__":
    main()
