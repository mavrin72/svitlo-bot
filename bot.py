"""Електрожаба 🐸⚡ — Telegram-бот графіків відключень світла.

Запускається з GitHub Actions кожні ~10 хвилин (одноразово, без постійного процесу):
  1. забирає нові повідомлення/кнопки з Telegram (getUpdates) і відповідає на них;
  2. завантажує актуальні графіки;
  3. надсилає підписникам попередження перед вимкненням/увімкненням
     і повідомлення, якщо графік змінився.

Стан (підписники, що вже надіслано) зберігається в state.json,
між запусками його переносить actions/cache.

Джерело даних: агрегатор https://github.com/chaichuk/UA-power-outages-monitor
"""

import hashlib
import json
import os
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

DATA_URL = os.environ.get(
    "DATA_URL",
    "https://raw.githubusercontent.com/chaichuk/UA-power-outages-monitor/main/artifacts/last-message.json",
)
TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
STATE_FILE = os.environ.get("STATE_FILE", "state.json")
LEAD_MIN = int(os.environ.get("LEAD_MINUTES", "30"))  # за скільки хвилин попереджати
DEFAULT_REGION = os.environ.get("DEFAULT_REGION", "khmelnytska-oblast")
TZ = ZoneInfo("Europe/Kyiv")

OFF = 2  # у джерелі: 1 — світло є, 2 — світла немає


# ---------------------------------------------------------------- Telegram

def tg(method, **params):
    if not TOKEN:
        print(f"[dry-run] {method}: {json.dumps(params, ensure_ascii=False)[:300]}")
        return {"ok": True, "result": []}
    data = urllib.parse.urlencode(
        {k: json.dumps(v) if isinstance(v, (dict, list)) else v for k, v in params.items()}
    ).encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{TOKEN}/{method}", data=data)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        print(f"Telegram {method} error {e.code}: {body}")
        return {"ok": False, "error_code": e.code, "description": body}


def send(chat_id, text, keyboard=None):
    params = {"chat_id": chat_id, "text": text, "parse_mode": "HTML",
              "disable_web_page_preview": "true"}
    if keyboard:
        params["reply_markup"] = {"inline_keyboard": keyboard}
    return tg("sendMessage", **params)


# ---------------------------------------------------------------- дані

def load_data():
    with urllib.request.urlopen(DATA_URL, timeout=30) as r:
        d = json.load(r)
    return {reg["cpu"]: reg for reg in d["regions"]}


def slots(region, queue, date):
    """Словник 'HH:MM' -> 1/2 на дату (str YYYY-MM-DD), або None якщо графіка немає."""
    return region.get("schedule", {}).get(queue, {}).get(date)


def intervals(day):
    """Список (початок, кінець) відключень за добу."""
    out, start = [], None
    for t in sorted(day) + ["24:00"]:
        off = day.get(t) == OFF
        if off and start is None:
            start = t
        elif not off and start is not None:
            out.append((start, t))
            start = None
    return out


def hours_off(day):
    return sum(1 for v in day.values() if v == OFF) / 2


def fmt_h(h):
    return f"{h:g}"


def day_text(region, queue, date, title):
    day = slots(region, queue, date)
    if not day:
        return f"<b>{title}</b>: графіка ще немає, ква 🤷"
    iv = intervals(day)
    if not iv:
        return f"<b>{title}</b>: відключень немає, квакаю від щастя 🎉"
    lines = "\n".join(f"  🔴 {a}–{b}" for a, b in iv)
    return f"<b>{title}</b> (без світла {fmt_h(hours_off(day))} год):\n{lines}"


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
    tl = timeline(region, queue, now)
    cur = None
    for ts, off in tl:
        if ts <= now:
            cur = off
        elif cur is not None and off != cur:
            return cur, ts
    return cur, None


def fmt_delta(delta):
    mins = max(0, int(delta.total_seconds() // 60))
    h, m = divmod(mins, 60)
    return f"{h} год {m:02d} хв" if h else f"{m} хв"


def status_text(region, queue, now):
    cur, nxt = current_and_next(region, queue, now)
    if cur is None:
        return "Ква… немає даних на зараз 🐸"
    icon = "🌑 Світла зараз немає — я тьмяна й сумна" if cur else "💚 Світло зараз є — я світюся!"
    if nxt:
        what = "увімкнуть" if cur else "вимкнуть"
        when = nxt.strftime("%H:%M") + ("" if nxt.date() == now.date() else " (завтра)")
        return f"{icon}\n⏱ {what} о {when} — через {fmt_delta(nxt - now)}"
    return icon


def full_text(region, queue, now):
    today = now.date()
    tomorrow = today + timedelta(days=1)
    emergency = "\n🚨 <b>Ква-тривога! Діють аварійні відключення — графік може не виконуватись</b>" if region.get("emergency") else ""
    return (
        f"🐸⚡ <b>{region['name_ua']}, черга {queue}</b>{emergency}\n\n"
        f"{status_text(region, queue, now)}\n\n"
        f"{day_text(region, queue, today.isoformat(), 'Сьогодні ' + today.strftime('%d.%m'))}\n\n"
        f"{day_text(region, queue, tomorrow.isoformat(), 'Завтра ' + tomorrow.strftime('%d.%m'))}"
    )


def sched_hash(region, queue, now):
    """{дата: хеш графіка} для сьогодні й завтра (лише дати, для яких графік є)."""
    res = {}
    for offset in (0, 1):
        d = (now + timedelta(days=offset)).date().isoformat()
        day = slots(region, queue, d)
        if day:
            res[d] = hashlib.sha1(json.dumps(day, sort_keys=True).encode()).hexdigest()[:12]
    return res


# ---------------------------------------------------------------- клавіатури

def region_keyboard(regions):
    btns = [{"text": r["name_ua"], "callback_data": f"r:{cpu}"} for cpu, r in regions.items()]
    return [btns[i:i + 2] for i in range(0, len(btns), 2)]


def queue_keyboard(region_cpu, region):
    qs = sorted(region.get("schedule", {}).keys(), key=lambda q: [int(x) for x in q.split(".")])
    btns = [{"text": q, "callback_data": f"q:{region_cpu}:{q}"} for q in qs]
    rows = [btns[i:i + 4] for i in range(0, len(btns), 4)]
    rows.append([{"text": "↩️ Інше болото (область)", "callback_data": "regions"}])
    return rows


MAIN_HELP = (
    "Що я вмію, ква:\n"
    "/now — графік на сьогодні й завтра\n"
    "/queue — змінити область чи чергу\n"
    "/stop — я замовкну 🤐\n\n"
    f"Квакну тобі за ~{LEAD_MIN} хв до вимкнення й увімкнення світла "
    "і скажу, якщо обленерго перепише графік.\n"
    "<i>Я жаба, сиджу на стовпі й прокидаюсь раз на 10–15 хв — тож відповідаю не миттєво 🐸💤</i>"
)


# ---------------------------------------------------------------- обробка повідомлень

def handle_updates(state, regions, now):
    params = {"timeout": 0, "allowed_updates": ["message", "callback_query"]}
    if state.get("offset"):
        params["offset"] = state["offset"]
    resp = tg("getUpdates", **params)
    if not resp.get("ok"):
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


def handle_message(msg, subs, regions, now):
    chat_id = str(msg["chat"]["id"])
    text = (msg.get("text") or "").strip().split("@")[0].lower()
    sub = subs.get(chat_id)

    if text in ("/start", "/queue"):
        if DEFAULT_REGION in regions and text == "/start":
            send(chat_id, f"Ква! Я Електрожаба 🐸⚡\nСиджу на стовпі й знаю всі графіки. Обери свою чергу ({regions[DEFAULT_REGION]['name_ua']}):",
                 queue_keyboard(DEFAULT_REGION, regions[DEFAULT_REGION]))
        else:
            send(chat_id, "З якого ти болота? Обери область 🐸", region_keyboard(regions))
    elif text == "/stop":
        if sub:
            sub["active"] = False
        send(chat_id, "Ква. Замовкаю 🤐 Скучатиму. Щоб я знову квакала — /start")
    elif text in ("/now", "/графік", "/today"):
        if sub and sub["region"] in regions:
            send(chat_id, full_text(regions[sub["region"]], sub["queue"], now))
        else:
            send(chat_id, "Ква? Я ще не знаю твою чергу — тисни /start")
    else:
        send(chat_id, MAIN_HELP)


def handle_callback(cq, subs, regions, now):
    chat_id = str(cq["message"]["chat"]["id"])
    data = cq.get("data", "")
    tg("answerCallbackQuery", callback_query_id=cq["id"])
    if data == "regions":
        send(chat_id, "З якого ти болота? Обери область 🐸", region_keyboard(regions))
    elif data.startswith("r:"):
        cpu = data[2:]
        if cpu in regions:
            send(chat_id, f"{regions[cpu]['name_ua']} — яка твоя черга?", queue_keyboard(cpu, regions[cpu]))
    elif data.startswith("q:"):
        _, cpu, queue = data.split(":", 2)
        if cpu not in regions:
            return
        region = regions[cpu]
        subs[chat_id] = {"region": cpu, "queue": queue, "active": True,
                         "hash": sched_hash(region, queue, now), "notified": []}
        send(chat_id, "✅ Ква! Тепер я стежу за твоєю чергою 🐸\n\n" + full_text(region, queue, now) + "\n\n" + MAIN_HELP)


# ---------------------------------------------------------------- сповіщення

def notify(state, regions, now):
    for chat_id, sub in state.get("subs", {}).items():
        if not sub.get("active") or sub["region"] not in regions:
            continue
        region, queue = regions[sub["region"]], sub["queue"]
        try:
            # 1) графік змінився або з'явився графік на завтра
            h = sched_hash(region, queue, now)
            old = sub.get("hash") if isinstance(sub.get("hash"), dict) else {}
            changed = any(d in old and old[d] != v for d, v in h.items())
            appeared = bool(old) and any(d not in old for d in h if d > now.date().isoformat())
            title = "🔄 <b>Ква?! Обленерго переписало графік</b>" if changed else "📅 <b>Ква! З'явився графік на завтра</b>"
            if changed or appeared:
                r = send(chat_id, title + "\n\n" + full_text(region, queue, now))
                if r.get("error_code") == 403:  # користувач заблокував бота
                    sub["active"] = False
                    continue
            sub["hash"] = h

            # 2) попередження перед зміною стану
            cur, nxt = current_and_next(region, queue, now)
            if cur is None or nxt is None:
                continue
            key = nxt.isoformat()
            if timedelta(0) < nxt - now <= timedelta(minutes=LEAD_MIN + 5) and key not in sub["notified"]:
                if cur:
                    text = f"💚 Ква-ква! Світло дадуть о {nxt:%H:%M} (через {fmt_delta(nxt - now)}) — скоро знову світитимусь!"
                else:
                    text = f"⚡ Ква! Світло вимкнуть о {nxt:%H:%M} (через {fmt_delta(nxt - now)}). Заряджай усе, що квакає 🔋🐸"
                r = send(chat_id, f"{text}\nЧерга {queue}")
                if r.get("error_code") == 403:
                    sub["active"] = False
                    continue
                sub["notified"] = (sub["notified"] + [key])[-20:]
        except Exception as e:
            print(f"notify {chat_id} failed: {e!r}")


# ---------------------------------------------------------------- main

def main():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            state = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        state = {}

    now = datetime.now(TZ)
    if len(sys.argv) > 1 and sys.argv[1] == "--now":  # для тестів: --now 2026-12-07T19:40
        now = datetime.fromisoformat(sys.argv[2]).replace(tzinfo=TZ)

    regions = load_data()
    handle_updates(state, regions, now)
    notify(state, regions, now)

    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
    active = sum(1 for s in state.get("subs", {}).values() if s.get("active"))
    print(f"ok: {active} active subscribers")


if __name__ == "__main__":
    main()
