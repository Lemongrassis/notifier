"""Чтение ставок с YCH.Commishes и FurAffinity. Только чтение, ничего не публикует."""
import os
import queue
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
PAUSE = 2.0          # пауза между запросами к одному сайту, сек
FA_GALLERY_DEPTH = 6  # сколько последних работ автора смотреть на FA
YCH_USER_DEPTH = 20   # сколько активных аукционов автора смотреть на YCH


class SourceError(Exception):
    """Понятная человеку ошибка: что не так со ссылкой или сайтом."""


class Bid:
    def __init__(self, key, who, amount, when, place, link):
        self.key = key        # уникальный ключ ставки, чтобы не присылать повторно
        self.who = who        # ник
        self.amount = amount  # текст ставки: "$70" или кусок комментария
        self.when = when      # datetime (UTC) или None
        self.place = place    # где: название аукциона/работы
        self.link = link


# ---------------------------------------------------------------- определение ссылки

def classify(url):
    """Возвращает (kind, normalized_url, label) или бросает SourceError."""
    url = url.strip()
    if not url.startswith("http"):
        url = "https://" + url
    p = urlparse(url)
    host = p.netloc.lower().removeprefix("www.")
    parts = [x for x in p.path.split("/") if x]
    if host == "ych.commishes.com":
        if len(parts) >= 3 and parts[0] == "auction" and parts[1] == "show":
            return "ych_auction", f"https://ych.commishes.com/auction/show/{parts[2]}/", parts[2]
        if len(parts) >= 2 and parts[0] == "user":
            return "ych_user", f"https://ych.commishes.com/user/{parts[1]}/", parts[1]
        raise SourceError("Это ссылка на YCH, но не на аукцион и не на профиль автора.")
    if host in ("furaffinity.net", "sfw.furaffinity.net"):
        if len(parts) >= 2 and parts[0] in ("view", "full") and parts[1].isdigit():
            return "fa_view", f"https://www.furaffinity.net/view/{parts[1]}/", parts[1]
        if len(parts) >= 2 and parts[0] in ("user", "gallery", "scraps"):
            name = parts[1].lower()
            return "fa_user", f"https://www.furaffinity.net/user/{name}/", name
        raise SourceError("Это ссылка на FA, но не на работу (/view/…) и не на профиль (/user/…).")
    raise SourceError("Поддерживаются только ych.commishes.com и furaffinity.net.")


# ---------------------------------------------------------------- YCH.Commishes

class YCH:
    def __init__(self):
        self.s = requests.Session()
        self.s.headers["User-Agent"] = UA

    def _json(self, url):
        url = url.rstrip("/") + ".json"
        try:
            r = self.s.get(url, timeout=30)
        except requests.RequestException as e:
            raise SourceError(f"YCH не отвечает ({type(e).__name__}).")
        time.sleep(PAUSE)
        if r.status_code == 404:
            raise SourceError("YCH: страница не найдена (аукцион удалён или ссылка неверная).")
        if r.status_code != 200:
            raise SourceError(f"YCH ответил ошибкой {r.status_code}.")
        try:
            return r.json()
        except ValueError:
            raise SourceError("YCH прислал непонятный ответ.")

    def auction(self, url):
        """-> (title, ends_datetime, [Bid], leader_text)"""
        d = self._json(url).get("payload") or {}
        title = d.get("title") or "аукцион"
        author = d.get("username") or ""
        place = f"{title} ({author})" if author else title
        link = url
        slots = d.get("slots") or {}
        bids = []
        leaders = []
        for slot_id, slot in slots.items():
            sname = slot.get("name") or ""
            many = len(slots) > 1
            slot_bids = slot.get("bids") or []
            for b in slot_bids:
                who = b.get("name") or (b.get("user") or {}).get("name") or "гость"
                if b.get("guest"):
                    who += " (гость)"
                amount = f"${_num(b.get('bid'))}"
                if many and sname:
                    amount += f" · слот «{sname}»"
                created = b.get("created")
                when = datetime.fromtimestamp(created, timezone.utc) if created else None
                key = f"ych:{d.get('id')}:{slot_id}:{who}:{b.get('bid')}:{created}"
                bids.append(Bid(key, who, amount, when, place, link))
            if slot_bids:
                top = max(slot_bids, key=lambda x: x.get("bid") or 0)
                leaders.append(f"{top.get('name')} ${_num(top.get('bid'))}")
        ends = d.get("endsunix")
        ends = datetime.fromtimestamp(ends, timezone.utc) if ends else None
        return place, ends, bids, ", ".join(leaders) or "ставок пока нет"

    def user_auctions(self, url):
        d = self._json(url)
        items = d.get("payload") or []
        out = []
        for it in items[:YCH_USER_DEPTH]:
            u = it.get("url") or ""
            if u.startswith("/"):
                u = "https://ych.commishes.com" + u
            if u:
                out.append(u)
        return out


def _num(x):
    if isinstance(x, float) and x.is_integer():
        return str(int(x))
    return str(x)


# ---------------------------------------------------------------- FurAffinity

# Ставка на FA = в комментарии есть любое число или слова sb / ab / auto buy.
BID_WORDS = re.compile(r"(?<![a-z])(sb|ab|auto[\s-]*buy)(?![a-z])", re.I)


def looks_like_bid(text):
    return bool(re.search(r"\d", text) or BID_WORDS.search(text))


def _is_challenge(html):
    return "Just a moment" in html[:3000] or "challenge-platform" in html


class FA:
    """Страницы FA открываются настоящим браузером (patchright), чтобы проходить Cloudflare.
    Браузер запускается при первом запросе и живёт, пока работает бот; профиль хранится
    на диске, поэтому пропуск Cloudflare и куки переживают перезапуск."""

    def __init__(self, cookie_a, cookie_b, profile_dir, headless=True):
        self.cookies = []
        if cookie_a and cookie_b:
            self.cookies = [{"name": n, "value": v, "domain": ".furaffinity.net", "path": "/"}
                            for n, v in (("a", cookie_a), ("b", cookie_b))]
        self.has_login = bool(self.cookies)
        self.profile_dir = str(profile_dir)
        self.headless = headless
        self._pw = None
        self._ctx = None
        self._xvfb = None
        self._blocked_until = 0  # после неудачи с Cloudflare какое-то время не пробуем

    def _display(self):
        """На сервере без монитора поднимает виртуальный экран Xvfb для окна браузера.
        -> True, если окно рисовать есть где."""
        if sys.platform != "linux" or os.environ.get("DISPLAY"):
            return True
        if self._xvfb and self._xvfb.poll() is None:
            return True
        if not shutil.which("Xvfb"):
            return False
        r, w = os.pipe()
        self._xvfb = subprocess.Popen(
            ["Xvfb", "-displayfd", str(w), "-screen", "0", "1366x768x24", "-nolisten", "tcp"],
            pass_fds=(w,), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        os.close(w)
        with os.fdopen(r) as f:
            num = f.readline().strip()  # Xvfb пишет сюда номер экрана, когда готов
        if not num.isdigit():
            self._xvfb.kill()
            self._xvfb = None
            return False
        os.environ["DISPLAY"] = f":{num}"
        print(f"FA: виртуальный экран :{num} запущен", flush=True)
        return True

    def _browser(self):
        if self._ctx is None:
            from patchright.sync_api import sync_playwright
            headless = self.headless or not self._display()
            # после перезапуска контейнера профиль может остаться «занятым» — снимаем замки
            for lock in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
                p = Path(self.profile_dir) / lock
                if p.is_symlink() or p.exists():
                    p.unlink(missing_ok=True)
            self._pw = sync_playwright().start()
            try:
                self._ctx = self._pw.chromium.launch_persistent_context(
                    self.profile_dir, channel="chromium", headless=headless,
                    no_viewport=True)
            except Exception:
                self._pw.stop()
                self._pw = None
                raise
            if self.cookies:
                self._ctx.add_cookies(self.cookies)
        return self._ctx

    def close(self):
        for stop in (self._ctx and self._ctx.close, self._pw and self._pw.stop):
            if stop:
                try:
                    stop()
                except Exception:
                    pass
        self._ctx = self._pw = None

    def _load(self, url):
        """-> (status, html). Ждёт, пока Cloudflare пропустит, до ~90 сек."""
        page = self._browser().new_page()
        try:
            resp = page.goto(url, wait_until="domcontentloaded", timeout=60000)
            status = resp.status if resp else 0
            html = ""
            for _ in range(45):
                try:
                    html = page.content()
                except Exception:  # страница как раз перезагружается после проверки
                    html = ""
                if html and not _is_challenge(html):
                    break
                page.wait_for_timeout(2000)
                status = 200  # после пройденной проверки сайт отдаёт обычную страницу
            if _is_challenge(html):  # для разбора: что именно показал Cloudflare
                shot = Path(self.profile_dir).parent / "fa-challenge.png"
                try:
                    page.screenshot(path=str(shot))
                    print(f"FA: проверка Cloudflare не пройдена ({page.title()!r}), снимок {shot}",
                          flush=True)
                except Exception as e:
                    print("FA: снимок не сохранился:", e, flush=True)
            return status, html
        finally:
            page.close()

    def human_check(self, url, commands, deadline):
        """Даёт человеку самому пройти проверку Cloudflare в браузере бота.
        Команды из очереди: ("shot", None, ответ) — снимок экрана, ("click", (x, y), ответ).
        -> True, когда FA пустил."""
        page = self._browser().new_page()
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=60000)
            while time.time() < deadline:
                try:
                    kind, arg, reply = commands.get(timeout=0.5)
                    try:
                        if kind == "shot":
                            reply.put(page.screenshot(type="jpeg", quality=70))
                        elif kind == "click":
                            page.mouse.click(*arg)
                            reply.put(True)
                    except Exception:
                        reply.put(None)
                except queue.Empty:
                    pass
                try:
                    html = page.content()
                except Exception:  # страница перезагружается после проверки
                    continue
                if html and not _is_challenge(html):
                    self._blocked_until = 0
                    return True
            return False
        finally:
            page.close()

    def _page(self, url):
        if time.time() < self._blocked_until:
            raise SourceError("FA не пускает бота (защита Cloudflare не пройдена).")
        try:
            status, html = self._load(url)
        except Exception as e:
            self.close()  # браузер мог упасть — в следующий раз запустится заново
            raise SourceError(f"FA не открылась в браузере ({type(e).__name__}).")
        time.sleep(PAUSE)
        if _is_challenge(html):
            self._blocked_until = time.time() + 600
            raise SourceError("FA не пускает бота (защита Cloudflare не пройдена).")
        if status != 200:
            raise SourceError(f"FA ответил ошибкой {status}.")
        low = html.lower()
        if "registered users only" in low or ("log in" in low and "mature" in low and "system message" in low):
            raise SourceError("FA показывает это только после входа: проверь куки аккаунта."
                              if self.has_login else "FA требует вход: добавь куки аккаунта.")
        if "system message" in low and "not in our database" in low:
            raise SourceError("FA: работа не найдена (удалена или ссылка неверная).")
        return BeautifulSoup(html, "html.parser")

    def submission(self, url):
        """-> (place, [Bid], comments_total)"""
        soup = self._page(url)
        sid = url.rstrip("/").split("/")[-1]
        title = _text(soup.select_one(".submission-title h2, .submission-title p, "
                                      "div.classic-submission-title h2")) or f"работа {sid}"
        head = soup.select_one(".submission-description-artist, .submission-id-sub-container, "
                               "div.classic-submission-title")
        artist_login = _login(head.select_one("a[href^='/user/']")) if head else ""
        artist = (_text(head.select_one(".c-usernameBlockSimple__displayName, "
                                        ".c-usernameBlock__displayName, a[href^='/user/'] strong"))
                  if head else "") or artist_login
        place = f"«{title}» ({artist})" if artist else f"«{title}»"

        bids = []
        total = 0
        for anchor in soup.find_all(id=re.compile(r"^cid:\d+$")):
            cid = anchor["id"].split(":")[1]
            box = _comment_box(anchor)
            if box is None:
                continue
            total += 1
            login, who = _comment_user(box)
            if artist_login and login == artist_login:
                continue  # ответы автора работы не считаем
            text = _text(box.select_one(".comment_text, .message-text, comment-user-text"))
            if not text or not looks_like_bid(text):
                continue
            when = None
            stamp = box.get("data-timestamp") or ""
            if stamp.isdigit():
                when = datetime.fromtimestamp(int(stamp), timezone.utc)
            snippet = text if len(text) <= 120 else text[:117] + "…"
            bids.append(Bid(f"fa:{sid}:{cid}", who, f"«{snippet}»", when, place,
                            f"https://www.furaffinity.net/view/{sid}/#cid:{cid}"))
        return place, bids, total

    def user_submissions(self, name):
        soup = self._page(f"https://www.furaffinity.net/gallery/{name}/")
        ids = []
        for a in soup.select("figure a[href^='/view/'], #gallery-gallery a[href^='/view/']"):
            m = re.match(r"/view/(\d+)/", a.get("href", ""))
            if m and m.group(1) not in ids:
                ids.append(m.group(1))
        if not ids and not soup.select("#gallery-gallery, section.gallery"):
            raise SourceError("FA: не нашла галерею автора (ник неверный или профиль скрыт).")
        return [f"https://www.furaffinity.net/view/{i}/" for i in ids[:FA_GALLERY_DEPTH]]


def _text(el):
    return " ".join(el.get_text(" ", strip=True).split()) if el else ""


def _comment_box(anchor):
    """Подняться от якоря cid:N к блоку одного комментария."""
    el = anchor
    for _ in range(6):
        if el is None:
            return None
        if el.select_one(".comment_text, .message-text, comment-user-text"):
            return el
        el = el.parent
    return None


def _login(a):
    """Логин из ссылки /user/<login>/."""
    m = re.match(r"/user/([^/?#]+)", (a.get("href") or "") if a else "")
    return m.group(1).lower() if m else ""


def _comment_user(box):
    """-> (логин, отображаемое имя) автора комментария."""
    login = _login(box.select_one("comment-username a[href^='/user/'], .comment_username a, "
                                  "a[href^='/user/']"))
    for sel in ("comment-username .js-displayName", ".c-usernameBlock__displayName",
                ".comment_username", "comment-username"):
        t = _text(box.select_one(sel))
        if t:
            return login, t.lstrip("@~")
    return login, login or "кто-то"
