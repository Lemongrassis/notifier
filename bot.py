"""Телеграм-бот: следит за новыми ставками на YCH.Commishes и в комментариях FurAffinity.

Запуск:  python bot.py
Проверка ссылки без Телеграма:  python bot.py --test <ссылка>
"""
import atexit
import html
import json
import queue
import random
import threading
import os
import re
import secrets
import sys
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse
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
ERROR_AFTER = int(os.environ.get("ERROR_AFTER_MINUTES", "30")) * 60  # столько молчим об ошибке
KEEP_DAYS = int(os.environ.get("KEEP_DAYS", "7"))  # сколько дней следить за ссылкой
TZ = ZoneInfo(os.environ.get("TIMEZONE", "Europe/Moscow"))
DATA_FILE = Path(os.environ.get("DATA_FILE", HERE / "data.json"))
SEEN_LIMIT = 5000
# адрес бота в интернете (на bothost — домен бота) и порт веб-страницы проверки FA
PUBLIC_URL = os.environ.get("PUBLIC_URL", "").rstrip("/")
PORT = int(os.environ.get("PORT", "8080"))

# Долгая работа (открыть сайты) идёт в отдельном потоке по очереди, чтобы бот
# сразу отвечал на сообщения. LOCK охраняет общие данные.
LOCK = threading.RLock()
JOBS = queue.Queue()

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
        if w.get("error") and "fail_since" not in w:  # раньше об ошибке писали сразу
            w.update(fail_since=time.time(), fail_last=time.time(), error_told=True)
    d["watches"] = [w for w in d["watches"] if w.get("chat")]
    d.pop("owner", None)
    return d


def save_data(d):
    with LOCK:
        _save(d)


def _save(d):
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


def next_delay():
    """Пауза до следующей проверки: около INTERVAL, но каждый раз немного разная."""
    return INTERVAL * random.uniform(0.8, 1.2)


def note_failure(w, err, now):
    """Запоминает неудачную проверку. -> True, если пора написать человеку:
    ссылка не открывается уже ERROR_AFTER подряд и об этом ещё не писали."""
    # долгий перерыв между попытками (бот или компьютер был выключен) — считаем заново
    if not w.get("fail_since") or now - w.get("fail_last", 0) > INTERVAL * 1.2 + ERROR_AFTER:
        w["fail_since"] = now
    w["fail_last"] = now
    w["error"] = str(err)
    if w.get("error_told") or now - w["fail_since"] < ERROR_AFTER:
        return False
    w["error_told"] = True
    return True


def note_success(w):
    """Ссылка открылась. -> True, если о сбое писали и надо сказать, что всё починилось."""
    told = bool(w.get("error_told"))
    w["error"] = None
    for k in ("fail_since", "fail_last", "error_told"):
        w.pop(k, None)
    return told


def check_all(data, tg, only_chat=None):
    """Проверяет ссылки и каждому присылает сводку по его ссылкам.
    only_chat — проверить только ссылки этого чата. -> число новых ставок"""
    out = {}     # chat -> {"new": [(watch, bid, first_seen)], "notes": [текст],
                 #          "failed": {ошибка: [watch]}, "fixed": [watch]}
    cache = {}   # одна ссылка у нескольких людей — открываем её один раз
    with LOCK:
        todo = [dict(w) for w in data["watches"]
                if (not only_chat or w["chat"] == only_chat) and days_left(w) > 0]
    for wc in todo:  # сайты открываем без блокировки — это долго
        if wc["url"] not in cache:
            try:
                cache[wc["url"]] = (fetch(wc), wc["place"])
            except SourceError as e:
                cache[wc["url"]] = e
    now = datetime.now(timezone.utc)
    with LOCK:
        return _apply(data, tg, only_chat, out, cache, now)


def _apply(data, tg, only_chat, out, cache, now):
    for w in list(data["watches"]):
        if only_chat and w["chat"] != only_chat:
            continue
        box = out.setdefault(w["chat"], {"new": [], "notes": [], "failed": {}, "fixed": []})
        if days_left(w) <= 0:
            box["notes"].append(card(T_BYE, f"⋆ {link(w)}",
                                     f"прошло {KEEP_DAYS} дн. — больше не слежу"))
            data["watches"].remove(w)
            continue
        if w["url"] not in cache:  # ссылку добавили, пока шла проверка
            continue
        res = cache[w["url"]]
        if isinstance(res, SourceError):
            if note_failure(w, res, now.timestamp()):
                box["failed"].setdefault(str(res), []).append(w)
            continue
        (bids, _, finished), w["place"] = res
        if note_success(w):
            box["fixed"].append(w)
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
            res = (f"♡ победила <b>{html.escape(top.who)}</b> — {html.escape(top.amount)}"
                   if top else "ставок не было")
            box["notes"].append(card(T_OVER, f"⋆ {link(w)}", res, "", "убрала из списка"))
            data["watches"].remove(w)
    _save(data)
    total = 0
    for chat, box in out.items():
        if box["new"]:
            tg.send(chat, format_digest(box["new"]))
            total += len(box["new"])
        # один сбой сайта — одно сообщение, сколько бы ссылок он ни задел
        for err, ws in box["failed"].items():
            head = "\n".join(f"⋆ {link(w)}" for w in ws)
            box["notes"].append(error_note(
                f"{head}\nне открывается уже {ERROR_AFTER // 60} мин, продолжаю пробовать", err))
        if box["fixed"]:
            box["notes"].append("\n".join(f"♡ {link(w)} снова проверяется" for w in box["fixed"]))
        for n in box["notes"]:
            tg.send(chat, *(n if isinstance(n, tuple) else (n,)))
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


# Оформление (cute-text): заголовок — курсив латиницей в рамке ୨୧, площадка — ⋆,
# строки — ♡, остальной текст обычный. Больше никаких символов и эмодзи.
T_NEW = "𝓷𝓮𝔀 𝓫𝓲𝓭𝓼"
T_ADDED = "𝓪𝓭𝓭𝓮𝓭"
T_OOPS = "𝓸𝓸𝓹𝓼"
T_OVER = "𝓪𝓾𝓬𝓽𝓲𝓸𝓷 𝓸𝓿𝓮𝓻"
T_BYE = "𝓫𝔂𝓮"
T_LIST = "𝓶𝔂 𝓵𝓲𝓼𝓽"
T_HELLO = "𝓫𝓲𝓭 𝓷𝓸𝓽𝓲𝓯𝓲𝓮𝓻"
T_REMOVED = "𝓻𝓮𝓶𝓸𝓿𝓮𝓭"

BTN_LIST = "♡ мои ссылки"
BTN_CHECK = "⋆ проверить сейчас"
BTN_HELP = "୨୧ помощь"
KEYBOARD = {"keyboard": [[{"text": BTN_LIST}, {"text": BTN_CHECK}], [{"text": BTN_HELP}]],
            "resize_keyboard": True, "is_persistent": True,
            "input_field_placeholder": "пришли ссылку ♡"}


def card(title, *lines):
    """Сообщение: шапка «୨୧ заголовок ୨୧», пустая строка, затем строки."""
    return "\n".join([f"<b>୨୧ {title} ୨୧</b>", "", *lines])


def error_note(head, err):
    """Сообщение об ошибке; если FA просит пройти проверку — с кнопкой на страницу проверки."""
    if "Cloudflare" in str(err) and PUBLIC_URL:
        return (card(T_OOPS, head,
                     "FA просит подтвердить, что ты человек.",
                     "♡ нажми кнопку, на странице поставь галочку — дальше бот справится сам"),
                {"inline_keyboard": [[{"text": "пройти проверку FA", "url": verify_link()}]]})
    return card(T_OOPS, head, html.escape(str(err)))


def format_digest(items):
    groups = {}
    for w, b, seen_at in items:
        groups.setdefault((w["kind"].startswith("ych"), b.place, b.link.split("#")[0]),
                          []).append((b, seen_at))
    lines = [datetime.now(TZ).strftime("%d.%m, %H:%M")]
    for (is_ych, place, url), rows in groups.items():
        site = "YCH" if is_ych else "FA"
        lines.append("")
        lines.append(f'⋆ <b>{site}</b> · <a href="{html.escape(url)}">{html.escape(place)}</a>')
        rows.sort(key=lambda r: r[0].when or r[1])
        for b, seen_at in rows:
            t = fmt_time(b.when) if b.when else "~" + fmt_time(seen_at)
            lines.append(f"♡ <b>{html.escape(b.who)}</b> — {html.escape(b.amount)} · {t}")
    return card(T_NEW, *lines)


HELP = card(
    T_HELLO,
    "Слежу за новыми ставками и раз в {m} мин присылаю сводку, если что-то появилось.",
    "",
    "<b>Что прислать</b>",
    "⋆ аукцион YCH — ych.commishes.com/auction/show/…",
    "⋆ автора YCH — ych.commishes.com/user/ник",
    "⋆ работу FA — furaffinity.net/view/…",
    "⋆ автора FA — furaffinity.net/user/ник (последние {d} работ)",
    "",
    "<b>Как это работает</b>",
    "♡ можно несколько ссылок в одном сообщении",
    "♡ каждую ссылку отслеживаю {k} дней, потом перестаю сама",
    "♡ сводки приходят тому, кто прислал ссылку",
    "♡ на FA ставка — комментарий с числом или sb / ab / auto buy",
    "",
    "Кнопки внизу: мои ссылки, проверить сейчас, помощь.",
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

    def send(self, chat, text, markup=None):
        parts = split_message(text)
        for i, part in enumerate(parts):
            extra = {"reply_markup": markup} if markup and i == len(parts) - 1 else {}
            try:
                self.call("sendMessage", chat_id=chat, text=part, parse_mode="HTML",
                          disable_web_page_preview=True, **extra)
            except Exception as e:  # не роняем бота из-за одного сообщения
                print("send error:", e, file=sys.stderr)

    def edit(self, chat, message_id, text, markup=None):
        try:
            self.call("editMessageText", chat_id=chat, message_id=message_id, text=text,
                      parse_mode="HTML", disable_web_page_preview=True,
                      reply_markup=markup or {"inline_keyboard": []})
        except Exception as e:
            print("edit error:", e, file=sys.stderr)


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


def list_view(data, chat):
    """-> (текст, кнопки) для списка ссылок чата."""
    mine = [w for w in data["watches"] if w["chat"] == chat]
    if not mine:
        return card(T_LIST, "Пока ничего не отслеживаю — пришли ссылку ♡"), None
    rows, buttons = [], []
    for i, w in enumerate(mine, 1):
        err = " · не открывается" if w.get("error") else ""
        left = max(1, round(days_left(w)))
        rows.append(f"♡ {i}. {link(w)} · ещё {left} дн.{err}")
        buttons.append({"text": f"убрать {i}", "callback_data": f"del:{w['id']}"})
    kb = [buttons[i:i + 3] for i in range(0, len(buttons), 3)]
    return card(T_LIST, *rows), {"inline_keyboard": kb}


def do_check(tg, data, chat):
    new = check_all(data, tg, only_chat=chat)
    with LOCK:
        failed = any(w["chat"] == chat and w.get("error") for w in data["watches"])
    if failed:  # человек сам попросил проверить — не делаем вид, что всё посмотрели
        tg.send(chat, "Не все ссылки сейчас открылись, попробую ещё раз сама ♡")
    elif new == 0:
        tg.send(chat, "Новых ставок нет ♡")
    with LOCK:
        blocked = [w for w in data["watches"]
                   if w["chat"] == chat and "Cloudflare" in (w.get("error") or "")]
    if blocked:  # напоминаем про проверку, даже если об ошибке уже писали
        tg.send(chat, *error_note(f"⋆ {link(blocked[0])}", blocked[0]["error"]))


def handle(tg, data, msg):
    chat = str(msg["chat"]["id"])
    text = (msg.get("text") or "").strip()
    cmd = text.split()[0].split("@")[0].lower() if text.startswith("/") else ""

    if cmd in ("/start", "/help") or text == BTN_HELP:
        tg.send(chat, HELP.format(m=INTERVAL // 60, d=6, k=KEEP_DAYS), KEYBOARD)
    elif cmd == "/list" or text == BTN_LIST:
        tg.send(chat, *list_view(data, chat))
    elif cmd == "/check" or text == BTN_CHECK:
        tg.send(chat, "⋆ проверяю, это может занять пару минут…")
        JOBS.put(lambda: do_check(tg, data, chat))
    elif cmd == "/del":  # старая команда, на всякий случай
        mine = [w for w in data["watches"] if w["chat"] == chat]
        nums = sorted({int(x) for x in re.findall(r"\d+", text)})
        removed = [mine[n - 1] for n in nums if 1 <= n <= len(mine)]
        with LOCK:
            for w in removed:
                if w in data["watches"]:
                    data["watches"].remove(w)
            _save(data)
        tg.send(chat, card(T_REMOVED, *(f"♡ {link(w)}" for w in removed)) if removed
                else "Открой «мои ссылки» и нажми «убрать» под нужной.")
    else:
        urls = URL_RE.findall(text)
        if not urls:
            tg.send(chat, "Пришли ссылку на аукцион YCH или работу / автора FA ♡", KEYBOARD)
            return
        tg.send(chat, "⋆ открываю ссылку, это может занять пару минут…")
        for u in urls:
            JOBS.put(lambda u=u: tg.send(chat, *as_msg(add_watch(data, u, chat))))


def handle_button(tg, data, q):
    """Нажатие кнопки под сообщением («убрать N»)."""
    msg = q.get("message") or {}
    chat = str(msg.get("chat", {}).get("id", ""))
    note = ""
    if q.get("data", "").startswith("del:"):
        wid = int(q["data"][4:])
        w = next((w for w in data["watches"] if w["id"] == wid and w["chat"] == chat), None)
        if w:
            with LOCK:
                if w in data["watches"]:
                    data["watches"].remove(w)
                _save(data)
            note = "убрала ♡"
        tg.edit(chat, msg["message_id"], *list_view(data, chat))
    try:
        tg.call("answerCallbackQuery", callback_query_id=q["id"], text=note)
    except Exception as e:
        print("callback error:", e, file=sys.stderr)


def as_msg(res):
    """Текст или (текст, кнопки) -> аргументы для tg.send."""
    return res if isinstance(res, tuple) and res[1] else ((res[0] if isinstance(res, tuple) else res), KEYBOARD)


def add_watch(data, raw_url, chat):
    try:
        kind, url, label = classify(raw_url)
    except SourceError as e:
        return card(T_OOPS, html.escape(raw_url), html.escape(str(e)))
    if any(w["url"] == url and w["chat"] == chat for w in data["watches"]):
        return "Эта ссылка уже в списке ♡"
    w = {"id": 0, "kind": kind, "url": url, "label": label, "place": None,
         "seen": [], "error": None, "chat": chat, "added": time.time()}
    try:
        bids, summary, finished = fetch(w)
    except SourceError as e:
        return error_note(f"Не получилось открыть {html.escape(url)}", e)
    if finished:
        return card(T_OVER, f"⋆ {link(w)}", "уже завершён — не добавляю")
    w["seen"] = [b.key for b in bids]  # уже существующие ставки не присылаем
    with LOCK:
        if any(x["url"] == url and x["chat"] == chat for x in data["watches"]):
            return "Эта ссылка уже в списке ♡"
        w["id"] = data["next_id"]
        data["watches"].append(w)
        data["next_id"] += 1
        _save(data)
    until = fmt_time(datetime.now(timezone.utc) + timedelta(days=KEEP_DAYS), full=True)
    return card(T_ADDED, f"⋆ {link(w)}", f"♡ {html.escape(summary)}",
                f"♡ слежу {KEEP_DAYS} дн., до {until}")


# ---------------------------------------------------------------- проверка FA руками
# Cloudflare иногда просит у браузера бота поставить галочку «я человек». Бот открывает
# страницу, где видно экран его браузера: человек сам нажимает галочку, бот только
# передаёт клик. После этого FA какое-то время пускает браузер без вопросов.

def _verify_key():
    """Секрет в ссылке: страница открывается только по ней. Хранится в папке данных,
    чтобы ссылки из старых сообщений работали и после перезапуска."""
    f = DATA_FILE.parent / "verify.key"
    try:
        return f.read_text().strip()
    except OSError:
        key = secrets.token_urlsafe(18)
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(key)
        return key


class Verify:
    key = _verify_key()
    commands = queue.Queue()
    active = threading.Event()
    passed_at = 0.0


def verify_link():
    return f"{PUBLIC_URL}/verify?k={Verify.key}"


def verify_session():
    while not Verify.commands.empty():
        Verify.commands.get_nowait()
    try:
        if fa.human_check("https://www.furaffinity.net/", Verify.commands, time.time() + 600):
            Verify.passed_at = time.time()
            print("FA: проверку прошли вручную", flush=True)
    finally:
        Verify.active.clear()


VERIFY_PAGE = """<!doctype html><html lang="ru"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>проверка FA</title>
<style>body{font-family:system-ui,sans-serif;margin:0;padding:16px;background:#fff7fa;color:#3a2a33}
h1{font-size:20px;font-weight:600;margin:0 0 6px}p{margin:4px 0 12px;font-size:15px}
img{max-width:100%;border:1px solid #e8cfd9;border-radius:8px;cursor:pointer;background:#fff}
#done{display:none;padding:12px;background:#e9f7ee;border-radius:8px;margin-bottom:12px}</style>
<h1>୨୧ проверка FA ୨୧</h1>
<p>Это экран браузера бота. Нажми галочку «Verify you are human» прямо на картинке.
Картинка обновляется сама.</p>
<div id="done">Готово ♡ FA пустил бота, страницу можно закрыть.</div>
<img id="s" alt="загружаю экран…">
<script>
const k=new URLSearchParams(location.search).get('k'), s=document.getElementById('s');
const load=()=>{s.src='/shot?k='+k+'&t='+Date.now()};
s.onload=()=>setTimeout(load,700); s.onerror=()=>setTimeout(load,1500); load();
s.onclick=e=>{const r=s.getBoundingClientRect();
 const x=Math.round((e.clientX-r.left)*s.naturalWidth/r.width),
       y=Math.round((e.clientY-r.top)*s.naturalHeight/r.height);
 fetch('/click?k='+k+'&x='+x+'&y='+y)};
setInterval(async()=>{try{const j=await(await fetch('/status?k='+k)).json();
 if(j.passed)document.getElementById('done').style.display='block'}catch(e){}},2000);
</script></html>"""


class Web(BaseHTTPRequestHandler):
    def log_message(self, *a):  # не засоряем логи
        pass

    def _send(self, code, body=b"", ctype="text/plain; charset=utf-8"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _ask(self, kind, arg=None, wait=8):
        reply = queue.Queue()
        Verify.commands.put((kind, arg, reply))
        try:
            return reply.get(timeout=wait)
        except queue.Empty:
            return None

    def do_GET(self):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        if u.path == "/health":
            return self._send(200, b"ok")
        if not secrets.compare_digest(q.get("k", ""), Verify.key):
            return self._send(404, b"not found")
        recently = time.time() - Verify.passed_at < 600
        if u.path == "/verify":
            if not Verify.active.is_set() and not recently:
                Verify.active.set()
                JOBS.put(verify_session)
            return self._send(200, VERIFY_PAGE.encode(), "text/html; charset=utf-8")
        if u.path == "/status":
            body = json.dumps({"active": Verify.active.is_set(), "passed": recently})
            return self._send(200, body.encode(), "application/json")
        if u.path == "/shot" and Verify.active.is_set():
            img = self._ask("shot")
            return self._send(200, img, "image/jpeg") if img else self._send(503)
        if u.path == "/click" and Verify.active.is_set():
            try:
                self._ask("click", (int(q["x"]), int(q["y"])), wait=5)
            except (KeyError, ValueError):
                return self._send(400)
            return self._send(200, b"ok")
        return self._send(503, b"busy")


def start_web():
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Web)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    print(f"Страница проверки FA: {PUBLIC_URL or '(PUBLIC_URL не задан)'} порт {PORT}", flush=True)


def worker():
    while True:
        job = JOBS.get()
        try:
            job()
        except Exception as e:
            print("ошибка задачи:", repr(e), file=sys.stderr, flush=True)


def main():
    if not TOKEN:
        sys.exit("Не задан BOT_TOKEN (см. .env.example).")
    print("Запускаюсь…", flush=True)
    tg = TG(TOKEN)
    data = load_data()
    me = tg.call("getMe")
    tg.call("deleteWebhook")  # если у токена был вебхук, getUpdates без этого не работает
    tg.call("setMyCommands", commands=[  # меню слева от поля ввода
        {"command": "list", "description": "мои ссылки"},
        {"command": "check", "description": "проверить сейчас"},
        {"command": "help", "description": "помощь"}])
    print(f"Бот @{me['username']} запущен. Проверка раз в {INTERVAL // 60} мин.")
    threading.Thread(target=worker, daemon=True).start()
    try:
        start_web()
    except OSError as e:
        print("веб-страница проверки не запустилась:", e, file=sys.stderr, flush=True)
    next_check = time.time() + 10
    checking = threading.Event()  # чтобы проверки не копились в очереди

    def periodic():
        try:
            check_all(data, tg)
        finally:
            checking.clear()

    while True:
        try:
            ups = tg.call("getUpdates", offset=data["offset"], timeout=25,
                          allowed_updates=["message", "callback_query"])
            for u in ups:
                data["offset"] = u["update_id"] + 1
                if "message" in u:
                    handle(tg, data, u["message"])
                elif "callback_query" in u:
                    handle_button(tg, data, u["callback_query"])
            save_data(data)
            if time.time() >= next_check:
                if data["watches"] and not checking.is_set():
                    checking.set()
                    JOBS.put(periodic)
                next_check = time.time() + next_delay()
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
