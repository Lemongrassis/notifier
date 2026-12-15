"""Телеграм-бот: следит за новыми ставками на YCH.Commishes и в комментариях FurAffinity.

Запуск:  python bot.py
Проверка ссылки без Телеграма:  python bot.py --test <ссылка>
"""
import atexit
import html
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

from sources import FA, YCH, SourceError, classify

HERE = Path(__file__).resolve().parent


# ---------------------------------------------------------------- настройки

def load_env():
    f = HERE / ".env"
    if f.exists():
        for line in f.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


load_env()
TOKEN = (os.environ.get("BOT_TOKEN") or os.environ.get("TELEGRAM_BOT_TOKEN")
         or os.environ.get("API_TOKEN") or "")
INTERVAL = int(os.environ.get("CHECK_MINUTES", "5")) * 60
KEEP_DAYS = int(os.environ.get("KEEP_DAYS", "7"))  # сколько дней следить за ссылкой
TZ = ZoneInfo(os.environ.get("TIMEZONE", "Europe/Moscow"))
DATA_FILE = Path(os.environ.get("DATA_FILE", HERE / "data.json"))
SEEN_LIMIT = 5000

ych = YCH()
fa = FA(os.environ.get("FA_COOKIE_A", ""), os.environ.get("FA_COOKIE_B", ""),
        profile_dir=os.environ.get("FA_PROFILE_DIR", HERE / ".fa-profile"),
        headless=os.environ.get("FA_HEADLESS", "0") == "1")
atexit.register(fa.close)


# ---------------------------------------------------------------- хранилище

def load_data():
    if DATA_FILE.exists():
        d = json.loads(DATA_FILE.read_text(encoding="utf-8"))
    else:
        d = {"offset": 0, "next_id": 1, "watches": []}
    # старый формат: все ссылки принадлежали одному хозяину
    for w in d["watches"]:
        w.setdefault("chat", d.get("owner"))
        w.setdefault("added", time.time())
    d["watches"] = [w for w in d["watches"] if w.get("chat")]
    d.pop("owner", None)
    return d


def save_data(d):
    DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = DATA_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(DATA_FILE)


# ---------------------------------------------------------------- сбор ставок

def fetch(w):
    """Все текущие ставки по одной отслеживаемой ссылке.
    -> (bids, summary_text, finished)"""
    kind, url = w["kind"], w["url"]
    if kind == "ych_auction":
        place, ends, bids, leader = ych.auction(url)
        w["place"] = place
        finished = bool(ends and ends < datetime.now(timezone.utc))
        when = f", до {fmt_time(ends, full=True)}" if ends and not finished else ""
        return bids, f"ставок: {len(bids)}, лидирует: {leader}{when}", finished
    if kind == "ych_user":
        bids, n = [], 0
        for u in ych.user_auctions(url):
            try:
                _, _, b, _ = ych.auction(u)
                bids += b
                n += 1
            except SourceError:
                continue
        w["place"] = f"автор {w['label']} на YCH"
        return bids, f"активных аукционов: {n}, ставок: {len(bids)}", False
    if kind == "fa_view":
        place, bids, total = fa.submission(url)
        w["place"] = place
        return bids, f"комментариев: {total}, похожих на ставки: {len(bids)}", False
    if kind == "fa_user":
        bids, n = [], 0
        for u in fa.user_submissions(w["label"]):
            _, b, _ = fa.submission(u)
            bids += b
            n += 1
        w["place"] = f"автор {w['label']} на FA"
        return bids, f"последних работ: {n}, комментариев-ставок: {len(bids)}", False
    raise SourceError("неизвестный тип ссылки")


def days_left(w):
    return KEEP_DAYS - (time.time() - w["added"]) / 86400


def check_all(data, tg, only_chat=None):
    """Проверяет ссылки и каждому присылает сводку по его ссылкам.
    only_chat — проверить только ссылки этого чата. -> число новых ставок"""
    out = {}     # chat -> {"new": [(watch, bid, first_seen)], "notes": [текст]}
    cache = {}   # одна ссылка у нескольких людей — открываем её один раз
    now = datetime.now(timezone.utc)
    for w in list(data["watches"]):
        if only_chat and w["chat"] != only_chat:
            continue
        box = out.setdefault(w["chat"], {"new": [], "notes": []})
        if days_left(w) <= 0:
            box["notes"].append(f"⏰ {link(w)} — прошло {KEEP_DAYS} дн., больше не слежу.")
            data["watches"].remove(w)
            continue
        if w["url"] not in cache:
            try:
                cache[w["url"]] = (fetch(w), w["place"])
            except SourceError as e:
                cache[w["url"]] = e
        res = cache[w["url"]]
        if isinstance(res, SourceError):
            if w.get("error") != str(res):
                box["notes"].append(f"⚠️ {link(w)}: {html.escape(str(res))}")
                w["error"] = str(res)
            continue
        (bids, _, finished), w["place"] = res
        if w.get("error"):
            box["notes"].append(f"✅ {link(w)}: снова проверяется.")
            w["error"] = None
        seen_list = w.get("seen", [])
        seen = set(seen_list)
        for b in bids:
            if b.key not in seen:
                box["new"].append((w, b, now))
                seen.add(b.key)
                seen_list.append(b.key)
        w["seen"] = seen_list[-SEEN_LIMIT:]
        if finished:
            top = max(bids, key=lambda b: _amount(b.amount), default=None)
            res = f"победила ставка {html.escape(top.who)} {html.escape(top.amount)}" if top else "ставок не было"
            box["notes"].append(f"🏁 {link(w)} — аукцион завершён, {res}. Убрала из списка.")
            data["watches"].remove(w)
    save_data(data)
    total = 0
    for chat, box in out.items():
        if box["new"]:
            tg.send(chat, format_digest(box["new"]))
            total += len(box["new"])
        for n in box["notes"]:
            tg.send(chat, n)
    return total


def _amount(text):
    m = re.search(r"\d+(\.\d+)?", text)
    return float(m.group()) if m else 0


# ---------------------------------------------------------------- оформление

def fmt_time(dt, full=False):
    if dt is None:
        return "?"
    local = dt.astimezone(TZ)
    today = datetime.now(TZ).date()
    if full or local.date() != today:
        return local.strftime("%d.%m %H:%M")
    return local.strftime("%H:%M")


def link(w):
    title = w.get("place") or w["label"]
    return f'<a href="{html.escape(w["url"])}">{html.escape(title)}</a>'


def format_digest(items):
    groups = {}
    for w, b, seen_at in items:
        groups.setdefault((w["kind"].startswith("ych"), b.place, b.link.split("#")[0]),
                          []).append((b, seen_at))
    lines = [f"🔔 <b>Новые ставки</b> · {datetime.now(TZ).strftime('%d.%m, %H:%M')}"]
    for (is_ych, place, url), rows in groups.items():
        icon, site = ("🎨", "YCH") if is_ych else ("🦊", "FA")
        page = url.split("#")[0]
        lines.append("")
        lines.append(f'{icon} <b>{site}</b> · <a href="{html.escape(page)}">{html.escape(place)}</a>')
        rows.sort(key=lambda r: r[0].when or r[1])
        for b, seen_at in rows:
            t = fmt_time(b.when) if b.when else "~" + fmt_time(seen_at)
            lines.append(f"• <b>{html.escape(b.who)}</b> — {html.escape(b.amount)} · {t}")
    return "\n".join(lines)


HELP = (
    "Я слежу за новыми ставками и раз в {m} мин присылаю сводку, если что-то появилось.\n\n"
    "<b>Что прислать:</b>\n"
    "• ссылку на аукцион YCH — ych.commishes.com/auction/show/…\n"
    "• ссылку на автора YCH — ych.commishes.com/user/ник (все его активные аукционы)\n"
    "• ссылку на работу FA — furaffinity.net/view/…\n"
    "• ссылку на автора FA — furaffinity.net/user/ник (последние {d} работ)\n\n"
    "Можно несколько ссылок в одном сообщении. Каждую ссылку отслеживаю {k} дней, "
    "потом перестаю сама. Сводки приходят тому, кто прислал ссылку.\n\n"
    "<b>Команды:</b>\n"
    "/list — что отслеживается (твои ссылки)\n"
    "/del 2 — убрать пункт 2\n"
    "/check — проверить прямо сейчас"
)


# ---------------------------------------------------------------- Телеграм

class TG:
    def __init__(self, token):
        self.base = f"https://api.telegram.org/bot{token}/"

    def call(self, method, **params):
        r = requests.post(self.base + method, json=params, timeout=60)
        d = r.json()
        if not d.get("ok"):
            raise RuntimeError(f"Telegram: {d.get('description')}")
        return d["result"]

    def send(self, chat, text):
        for part in split_message(text):
            try:
                self.call("sendMessage", chat_id=chat, text=part, parse_mode="HTML",
                          disable_web_page_preview=True)
            except Exception as e:  # не роняем бота из-за одного сообщения
                print("send error:", e, file=sys.stderr)


def split_message(text, limit=4000):
    parts, cur = [], ""
    for line in text.split("\n"):
        if len(cur) + len(line) + 1 > limit:
            parts.append(cur)
            cur = ""
        cur += line + "\n"
    if cur.strip():
        parts.append(cur)
    return parts


URL_RE = re.compile(r"(?:https?://)?(?:www\.|sfw\.)?(?:ych\.commishes\.com|furaffinity\.net)/\S+", re.I)


def handle(tg, data, msg):
    chat = str(msg["chat"]["id"])
    text = (msg.get("text") or "").strip()
    cmd = text.split()[0].split("@")[0].lower() if text.startswith("/") else ""
    mine = [w for w in data["watches"] if w["chat"] == chat]

    if cmd in ("/start", "/help"):
        tg.send(chat, HELP.format(m=INTERVAL // 60, d=6, k=KEEP_DAYS))
    elif cmd == "/list":
        if not mine:
            tg.send(chat, "Пока ничего не отслеживаю. Пришли ссылку.")
        else:
            rows = []
            for i, w in enumerate(mine, 1):
                err = " ⚠️" if w.get("error") else ""
                left = max(1, round(days_left(w)))
                rows.append(f"{i}. {link(w)}{err} · ещё {left} дн.")
            tg.send(chat, "<b>Отслеживаю:</b>\n" + "\n".join(rows))
    elif cmd == "/del":
        nums = sorted({int(x) for x in re.findall(r"\d+", text)})
        removed = [mine[n - 1] for n in nums if 1 <= n <= len(mine)]
        for w in removed:
            data["watches"].remove(w)
        save_data(data)
        tg.send(chat, ("Убрала: " + ", ".join(link(w) for w in removed)) if removed
                else "Укажи номер из /list, например: /del 2")
    elif cmd == "/check":
        tg.send(chat, "Проверяю…")
        if check_all(data, tg, only_chat=chat) == 0:
            tg.send(chat, "Новых ставок нет.")
    else:
        urls = URL_RE.findall(text)
        if not urls:
            tg.send(chat, "Пришли ссылку на аукцион YCH или работу/автора FA. /help — подсказка.")
            return
        for u in urls:
            tg.send(chat, add_watch(data, u, chat))


def add_watch(data, raw_url, chat):
    try:
        kind, url, label = classify(raw_url)
    except SourceError as e:
        return f"❌ {html.escape(raw_url)}\n{html.escape(str(e))}"
    if any(w["url"] == url and w["chat"] == chat for w in data["watches"]):
        return "Эта ссылка уже отслеживается."
    w = {"id": data["next_id"], "kind": kind, "url": url, "label": label, "place": None,
         "seen": [], "error": None, "chat": chat, "added": time.time()}
    try:
        bids, summary, finished = fetch(w)
    except SourceError as e:
        return f"❌ Не получилось открыть {html.escape(url)}\n{html.escape(str(e))}"
    if finished:
        return f"Аукцион {link(w)} уже завершён, не добавляю."
    w["seen"] = [b.key for b in bids]  # уже существующие ставки не присылаем
    data["watches"].append(w)
    data["next_id"] += 1
    save_data(data)
    return (f"✅ Добавила: {link(w)}\n{html.escape(summary)}\n"
            f"Слежу {KEEP_DAYS} дн., до {fmt_time(datetime.now(timezone.utc) + timedelta(days=KEEP_DAYS), full=True)}.")


def main():
    if not TOKEN:
        sys.exit("Не задан BOT_TOKEN (см. .env.example).")
    print("Запускаюсь…", flush=True)
    tg = TG(TOKEN)
    data = load_data()
    me = tg.call("getMe")
    tg.call("deleteWebhook")  # если у токена был вебхук, getUpdates без этого не работает
    print(f"Бот @{me['username']} запущен. Проверка раз в {INTERVAL // 60} мин.")
    next_check = time.time() + 10
    while True:
        try:
            ups = tg.call("getUpdates", offset=data["offset"], timeout=25,
                          allowed_updates=["message"])
            for u in ups:
                data["offset"] = u["update_id"] + 1
                if "message" in u:
                    handle(tg, data, u["message"])
            save_data(data)
            if time.time() >= next_check:
                if data["watches"]:
                    check_all(data, tg)
                next_check = time.time() + INTERVAL
        except KeyboardInterrupt:
            break
        except Exception as e:
            print("ошибка цикла:", repr(e), file=sys.stderr)
            time.sleep(15)


def test(url):
    """Проверка ссылки без Телеграма: показывает, что увидел бот."""
    kind, norm, label = classify(url)
    w = {"kind": kind, "url": norm, "label": label, "place": None}
    bids, summary, finished = fetch(w)
    print(f"Тип: {kind}\nСсылка: {norm}\nМесто: {w['place']}\nИтог: {summary}\nЗавершён: {finished}\n")
    now = datetime.now(timezone.utc)
    sample = sorted(bids, key=lambda b: b.when or now)[-4:]
    print("Так выглядела бы сводка, если бы последние ставки были новыми:\n")
    print(re.sub(r"<[^>]+>", "", format_digest([(w, b, now) for b in sample])) if sample else "(ставок нет)")


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if len(sys.argv) >= 3 and sys.argv[1] == "--test":
        test(sys.argv[2])
    else:
        main()
