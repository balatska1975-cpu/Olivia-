"""Публікація в Instagram через Zernio: фото, карусель до 10 файлів, рілс. Ключ тільки в Railway → Variables: ZERNIO_API_KEY.
Головне правило: пост виходить ТІЛЬКИ після «✅» або «+» під останнім прев'ю (кнопка пам'ятає номер правки).
Файли лежать на диску поруч із базою, Instagram забирає їх за адресою PUBLIC_URL/igm/<файл>.
Розклад тримає Zernio: запланований пост вийде, навіть якщо агент у ту хвилину перезапускається.
Стани в таблиці igposts: ask (питаємо куди) → draft → sending → published / scheduled / failed / unsure / cancelled / expired."""
import asyncio
import io
import json
import logging
import os
import re
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
from PIL import Image, ImageCms, ImageOps
from telegram import InputMediaPhoto, InputMediaVideo
from telegram.error import TelegramError

import config
import db
import posts
import texts as T

log = logging.getLogger("agent.instagram")
API = "https://zernio.com/api/v1"
DIR = os.path.join(os.path.dirname(os.path.abspath(config.DB_PATH)), "igm")
NAME = re.compile(r"[0-9a-f]{32}\.(?:jpg|mp4|mov)")
MAX_FILE = 20 * 1024 * 1024      # більше Telegram агентові не віддає
CAPTION, TAGS = 2200, 30         # межі Instagram
REEL, CARD_VIDEO = 90, 60        # секунд: рілс і відео в каруселі
TALL, WIDE = 4 / 5, 1.91         # межі пропорцій фото в стрічці
FIELD = (250, 246, 241)          # світлі поля навколо задовгого фото
ALBUM_WAIT = 2.5                 # альбом приходить окремими повідомленнями: чекаємо решту
RESUME = 1800                    # після перезапуску продовжуємо підтверджену публікацію, якщо їй менше 30 хвилин
GIVE_UP = 3 * 3600               # скільки чекаємо результат від Zernio
esc, say, kb, state = posts.esc, posts.say, posts.kb, posts.state
FILES = {}  # початок адреси → функція(назва файлу), яка дає шлях або None
HOOKS = {}  # адреса → функція(заголовки, тіло), True якщо прийнято
PAGES = {}  # початок адреси → функція(метод, решта адреси, тіло): (код, JSON[, інший тип]) або None, якщо адреса чужа (konektor.py, planer.py)
_albums, _busy, _active, _skip = {}, {}, set(), set()

# «В інстаграм: …», «Опублікуй в інсту …»: слова для агента, в опис поста не йдуть
_IG = r"(?:(?:мій|наш)\s+)?(?:інстаграм\w*|инстаграм\w*|інст[ауіи]|инст[ауы]|instagram|insta)"
_DO = r"(?:опублік\w+|опублик\w+|запост\w+|виклад\w+|постав\w*)"
ROUTE = re.compile(rf"^\s*(?:{_DO}\s+(?:(?:це|в|у|до|на)\s+)*{_IG}(?!\w)|(?:(?:в|у|до|для)\s+)?{_IG}(?=\s*(?:[:.!\n]|$)))[ \t]*[:.,!\-–—]*\s*", re.I)
ROUTE_END = re.compile(rf"(?:^|\n)\s*(?:{_DO}\s+)?(?:(?:в|у|до|для)\s+)?{_IG}\s*[.!]*\s*$", re.I)


class IGError(Exception):
    """Текст уже зрозумілий власниці. unsure=True: невідомо, чи пост вийшов."""

    def __init__(self, text, unsure=False):
        super().__init__(text)
        self.unsure = unsure


# ================== база ==================

def setup(path=None):
    with db.conn(path) as c:
        c.execute("""CREATE TABLE IF NOT EXISTS igposts (id INTEGER PRIMARY KEY AUTOINCREMENT, owner INTEGER, items TEXT,
            caption TEXT DEFAULT '', html TEXT DEFAULT '', at INTEGER DEFAULT 0, rev INTEGER DEFAULT 0, status TEXT,
            zid TEXT DEFAULT '', ikey TEXT DEFAULT '', url TEXT DEFAULT '', created INTEGER, sent_at INTEGER DEFAULT 0)""")


def row(pid):
    with db.conn() as c:
        r = c.execute("SELECT * FROM igposts WHERE id=?", (pid,)).fetchone()
    return dict(r) if r else None


def rows(*status):
    with db.conn() as c:
        return [dict(r) for r in c.execute(f"SELECT * FROM igposts WHERE status IN ({','.join('?' * len(status))}) ORDER BY at, id",
                                           status).fetchall()]


def change(pid, **f):
    """Правка чернетки: старі кнопки перестають діяти."""
    sets = "".join(f"{k}=?, " for k in f)
    with db.conn() as c:
        return c.execute(f"UPDATE igposts SET {sets}rev=rev+1 WHERE id=? AND status='draft'", (*f.values(), pid)).rowcount == 1


def move(pid, old, new, rev=None, **f):
    """Перехід зі стану в стан рівно один раз: подвійне натискання не дасть двох постів."""
    sets = "".join(f", {k}=?" for k in f)
    q, a = f"UPDATE igposts SET status=?{sets} WHERE id=? AND status=?", [new, *f.values(), pid, old]
    if rev is not None:
        q, a = q + " AND rev=?", a + [rev]
    with db.conn() as c:
        return c.execute(q, a).rowcount == 1


# ================== адреса для файлів ==================

def model_photos(key):
    """Фото моделі, які справді є в папці images."""
    p = T.PRODUCT_PHOTOS.get(key) or []
    here = os.path.dirname(os.path.abspath(__file__))
    return [os.path.join(here, x) for x in ([p] if isinstance(p, str) else p) if x.endswith(".jpg") and os.path.isfile(os.path.join(here, x))]


def model_files():
    return {os.path.basename(f): f for k in T.PRODUCTS for f in model_photos(k)}


class _Files(BaseHTTPRequestHandler):
    """Віддає тільки файли постів із папки igm і фото моделей, які є в продажу. Нічого іншого з диска не видно."""
    timeout = 60
    server_version, sys_version = "agent", ""

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/", "/igm/ping"):
            return self._out(200, b"ok", "text/plain")
        if self._page(path, b""):
            return None
        name = path[5:] if path.startswith("/igm/") else ""
        file = os.path.join(DIR, name) if NAME.fullmatch(name) else model_files().get(path[6:]) if path.startswith("/foto/") else next((f(path[len(p):]) for p, f in FILES.items() if path.startswith(p)), None)
        if not file:
            return self._out(404, b"", "text/plain")
        name = file
        try:
            with open(file, "rb") as f:
                size = os.fstat(f.fileno()).st_size
                a, b, code = 0, size - 1, 200
                m = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range") or "")
                if m and (m[1] or m[2]):
                    a = int(m[1]) if m[1] else max(0, size - int(m[2]))
                    b = min(int(m[2]), size - 1) if m[1] and m[2] else size - 1
                    code = 206
                    if a > b:
                        return self._out(416, b"", "text/plain", {"Content-Range": f"bytes */{size}"})
                kind = {"jpg": "image/jpeg", "mp4": "video/mp4", "mov": "video/quicktime"}[name[-3:]]
                self.send_response(code)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(b - a + 1))
                self.send_header("Accept-Ranges", "bytes")
                if code == 206:
                    self.send_header("Content-Range", f"bytes {a}-{b}/{size}")
                self.end_headers()
                if self.command == "HEAD":
                    return
                f.seek(a)
                left = b - a + 1
                while left > 0:
                    part = f.read(min(65536, left))
                    if not part:
                        break
                    self.wfile.write(part)
                    left -= len(part)
        except FileNotFoundError:
            self._out(404, b"", "text/plain")
        except OSError:  # той, хто качав, від'єднався
            self.close_connection = True

    do_HEAD = do_GET

    def do_DELETE(self):
        if not self._page(self.path.split("?")[0], b""):
            self._out(404, b"", "text/plain")

    def _page(self, path, body):
        """Адреси з PAGES. True, якщо вже відповіли."""
        got = next((f(self.command, path[len(p):], body) for p, f in PAGES.items() if path.startswith(p)), None)
        if got:
            self._out(got[0], got[1], got[2] if len(got) > 2 else "application/json", {"Cache-Control": "no-store", **({"Allow": "POST"} if got[0] == 405 else {})})
        return bool(got)

    def do_POST(self):
        """Сповіщення від Zernio (comments.py) і конектор (konektor.py). Без правильного підпису чи ключа нічого не приймаємо."""
        path = self.path.split("?")[0]
        take, n = HOOKS.get(path), self.headers.get("Content-Length") or ""
        page = any(path.startswith(p) for p in PAGES)
        if not (take or page) or not n.isdigit() or not 0 < int(n) <= 262144:
            self.close_connection = True
            return self._out(404, b"", "text/plain")
        try:
            if page:
                return None if self._page(path, self.rfile.read(int(n))) else self._out(404, b"", "text/plain")
            ok = take(self.headers, self.rfile.read(int(n)))
        except Exception:
            log.exception("hook")
            return self._out(500, b"", "text/plain")
        self._out(200 if ok else 401, b"ok" if ok else b"", "text/plain")

    def _out(self, code, body, kind, extra=None):
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def log_message(self, *a):
        pass


def serve():
    """Запускає роздачу файлів. Якщо не вийшло, решта агента працює далі."""
    os.makedirs(DIR, exist_ok=True)
    started = []
    for port in sorted({8080, config.PORT}):
        try:
            s = ThreadingHTTPServer(("0.0.0.0", port), _Files)
            s.daemon_threads = True
            threading.Thread(target=s.serve_forever, daemon=True).start()
            started.append(s)
        except OSError as e:
            log.warning("port %s: %s", port, e)
    return started


async def reachable(files=()):
    """Чи відкриваються файли ззовні, за тією самою адресою, яку отримає Instagram."""
    async with httpx.AsyncClient(timeout=20) as c:
        for name in files or ("ping",):
            for i in range(3):
                try:
                    if (await c.head(f"{config.PUBLIC_URL}/igm/{name}")).status_code == 200:
                        break
                except httpx.HTTPError as e:
                    log.warning("public url: %s", type(e).__name__)
                await asyncio.sleep(2 * i)
            else:
                return False
    return True


# ================== Zernio ==================

async def call(method, path, body=None, params=None, key="", timeout=40, base=""):
    """(код, відповідь). Ключ тільки в заголовку: ні в адресу, ні в журнал він не потрапляє."""
    if not config.ZERNIO_API_KEY:
        raise IGError(T.IG_NO_KEY)
    head = {"Authorization": f"Bearer {config.ZERNIO_API_KEY}"}
    if key:
        head["Idempotency-Key"] = key
    async with httpx.AsyncClient(timeout=timeout) as c:
        r = await c.request(method, (base or API) + path, headers=head, json=body, params=params)
    try:
        d = r.json()
    except ValueError:
        d = {}
    d = d if isinstance(d, dict) else {}
    if r.status_code >= 400:
        log.warning("zernio %s %s: %s %s", method, path, r.status_code, _safe(d.get("error"))[:200])
    return r.status_code, d


def _safe(text):
    s = str(text or "")
    return s.replace(config.ZERNIO_API_KEY, "***") if config.ZERNIO_API_KEY else s


REASONS = (("limit for this account|publishing limit|limit was reached", "IG_WHY_LIMIT"), ("spam", "IG_WHY_SPAM"),
           ("duplicate|identical content", "IG_WHY_SAME"),
           ("disconnect|reconnect|token|expired|permission|session", "IG_WHY_RECONNECT"),
           ("could not download|cannot fetch|fetch|unreachable", "IG_WHY_FETCH"),
           ("aspect|ratio|resolution|codec|format|duration|too long|too large|process video|dimensions", "IG_WHY_FILE"),
           ("caption|2,?200|hashtag", "IG_WHY_CAPTION"))


def why(text, code=0):
    """Причина простими словами."""
    if code == 401:
        return T.IG_BAD_KEY
    if code == 402:
        return T.IG_WHY_PLAN
    s = _safe(text)
    for pattern, name in REASONS:
        if re.search(pattern, s, re.I):
            return getattr(T, name)
    if code == 429:
        return T.IG_WHY_BUSY
    if code >= 500:
        return T.IG_WHY_ZERNIO
    return T.IG_WHY_OTHER.format(err=esc(s[:150])) if s else T.IG_WHY_UNKNOWN


async def account():
    """Підключений Instagram зі списку Zernio."""
    try:
        code, d = await call("GET", "/accounts", params={"platform": "instagram"})
    except httpx.HTTPError as e:
        log.warning("zernio accounts: %s", type(e).__name__)
        raise IGError(T.IG_WHY_ZERNIO)
    if code != 200:
        raise IGError(why(d.get("error"), code))
    got = [a for a in d.get("accounts") or [] if a.get("platform") == "instagram"]
    if not got:
        raise IGError(T.IG_NOT_CONNECTED)
    mine = [a for a in got if str(a.get("username") or "").lstrip("@").lower() == T.IG_NAME] or got
    if len(mine) > 1 and mine is got:
        raise IGError(T.IG_WHICH_ACCOUNT)
    if mine[0].get("isActive") is False:
        raise IGError(T.IG_WHY_RECONNECT)
    return mine[0]


async def get_post(zid):
    """Пост із Zernio, None якщо його там немає."""
    code, d = await call("GET", f"/posts/{zid}")
    if code == 404:
        return None
    if code != 200:
        raise IGError(why(d.get("error"), code), unsure=True)
    return d.get("post") or d


def look(p):
    """(стан, посилання, помилка) саме для Instagram."""
    leg = next((x for x in p.get("platforms") or [] if x.get("platform") == "instagram"), {})
    st = p.get("status") or ""
    if leg.get("status") in ("published", "failed"):
        st = leg["status"]
    return ("failed" if st == "partial" else st), leg.get("platformPostUrl") or "", leg.get("errorMessage") or leg.get("error") or ""


async def create(p, acc):
    """Створює пост у Zernio. Повтор іде з тим самим ключем посту, тому другого поста Zernio не зробить."""
    body = {"content": p["caption"], "platforms": [{"platform": "instagram", "accountId": acc["_id"]}],
            "mediaItems": [{"type": i["k"], "url": f"{config.PUBLIC_URL}/igm/{i['f']}"} for i in json.loads(p["items"])]}
    if p["at"]:
        body.update(scheduledFor=datetime.fromtimestamp(p["at"], timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), timezone="UTC")
    else:
        body["publishNow"] = True
    lost = False  # чи могла попередня спроба вже дійти до Zernio
    for i in range(4):
        if i:
            await asyncio.sleep(15 * i)
        try:
            code, d = await call("POST", "/posts", body, key=p["ikey"], timeout=httpx.Timeout(240, connect=20))
        except httpx.ConnectError:
            continue
        except httpx.HTTPError as e:
            log.warning("zernio create %s: %s", p["id"], type(e).__name__)
            lost = True
            continue
        if code >= 500:
            lost = True
            continue
        if code == 409:
            old = (d.get("details") or {}).get("existingPostId")
            if lost and old:
                got = await get_post(old)
                if got:
                    return got
            if lost:
                continue
            raise IGError(T.IG_WHY_SAME)
        if code >= 400:
            raise IGError(why(d.get("error") or d.get("message"), code))
        if not (d.get("post") or {}).get("_id"):
            raise IGError(T.IG_WHY_UNKNOWN, unsure=True)
        return d["post"]
    raise IGError(T.IG_WHY_ZERNIO, unsure=lost)


# ================== файли ==================

def _photo(data, ratio, out):
    """Фото → jpg для Instagram. Не обрізаємо: якщо пропорції не ті, додаємо світлі поля. Повертає пропорції."""
    im = Image.open(io.BytesIO(data))
    icc = im.info.get("icc_profile")
    im = ImageOps.exif_transpose(im)
    if im.mode in ("RGBA", "LA", "P"):
        im = im.convert("RGBA")
        back = Image.new("RGB", im.size, FIELD)
        back.paste(im, mask=im.getchannel("A"))
        im = back
    elif icc and im.mode in ("RGB", "CMYK"):
        try:
            im = ImageCms.profileToProfile(im, ImageCms.ImageCmsProfile(io.BytesIO(icc)), ImageCms.createProfile("sRGB"), outputMode="RGB")
        except (ImageCms.PyCMSError, OSError):
            pass
    im = im.convert("RGB")
    ratio = min(max(ratio or im.width / im.height, TALL), WIDE)
    w, h = im.size
    W, H = (w, round(w / ratio)) if w / h > ratio else (round(h * ratio), h)
    k = min(1440, max(W, 320)) / W
    size = (round(W * k), round(H * k))
    if k != 1:
        im = im.resize((min(size[0], max(1, round(w * k))), min(size[1], max(1, round(h * k)))), Image.LANCZOS)
    if abs(size[0] - im.width) > 2 or abs(size[1] - im.height) > 2:
        page = Image.new("RGB", size, FIELD)
        page.paste(im, ((size[0] - im.width) // 2, (size[1] - im.height) // 2))
        im = page
    im.save(out, "JPEG", quality=93, subsampling=0)
    return ratio


async def fetch(bot, items):
    """Завантажує файли з Telegram і готує їх. Кидає IGError, якщо якийсь не підходить."""
    os.makedirs(DIR, exist_ok=True)
    ratio, many = None, len(items) > 1
    for i in items:
        if i.get("size", 0) > MAX_FILE:
            raise IGError(T.IG_BIG)
        if i["k"] == "video" and i.get("dur", 0) > (CARD_VIDEO if many else REEL):
            raise IGError(T.IG_LONG_VIDEO.format(n=CARD_VIDEO if many else REEL, dur=i["dur"]))
        if i["k"] == "video" and 0 < i.get("dur", 0) < 3:
            raise IGError(T.IG_SHORT_VIDEO)
    try:
        for i in items:
            name = uuid.uuid4().hex + "." + i["ext"]
            path = os.path.join(DIR, name)
            try:
                f = await bot.get_file(i["fid"])
                if i["k"] == "video":
                    await f.download_to_drive(path)
                    ratio = ratio or i.get("ratio")
                else:
                    data = bytes(await f.download_as_bytearray())
                    got = await asyncio.to_thread(_photo, data, ratio if many else None, path)
                    ratio = ratio or got  # Instagram показує всю карусель у пропорціях першого файлу
            except TelegramError as e:
                raise IGError(T.IG_BIG if "too big" in str(e).lower() else T.IG_NO_DOWNLOAD)
            except (OSError, ValueError, Image.DecompressionBombError) as e:
                log.warning("photo: %s", e)
                raise IGError(T.IG_BAD_PHOTO)
            i["f"] = name
    except IGError:
        drop_files(items)
        raise
    return items


def drop_files(items):
    for i in items:
        if i.get("f"):
            try:
                os.remove(os.path.join(DIR, i["f"]))
            except OSError:
                pass


def what(items):
    v = sum(i["k"] == "video" for i in items)
    if len(items) == 1:
        return T.IG_REEL if v else T.IG_PHOTO
    return T.IG_CAROUSEL.format(n=len(items))


# ================== що надіслала власниця ==================

def media_of(msg):
    if msg.photo:
        p = msg.photo[-1]
        return {"k": "image", "fid": p.file_id, "size": p.file_size or 0, "ext": "jpg"}
    v, d = msg.video, msg.document
    if v:
        mov = (v.mime_type or "") == "video/quicktime"
        return {"k": "video", "fid": v.file_id, "size": v.file_size or 0, "ext": "mov" if mov else "mp4",
                "dur": int(getattr(v.duration, "total_seconds", lambda: v.duration)()), "ratio": v.width / v.height if v.width and v.height else None}
    mime = (d.mime_type or "") if d else ""
    if mime.startswith("image/"):
        return {"k": "image", "fid": d.file_id, "size": d.file_size or 0, "ext": "jpg", "doc": 1}
    if mime in ("video/mp4", "video/quicktime"):
        return {"k": "video", "fid": d.file_id, "size": d.file_size or 0, "ext": "mov" if mime.endswith("quicktime") else "mp4", "doc": 1}
    return None


def route(text):
    """(чи сказано «в інстаграм», опис без цих слів)"""
    m = ROUTE.match(text) or ROUTE_END.search(text)
    return (True, (text[:m.start()] + text[m.end():]).strip()) if m else (False, text.strip())


async def on_message(context, msg, uid):
    """True, якщо повідомлення власниці про Instagram."""
    st, group = state(uid), msg.media_group_id
    if st.startswith("ask"):
        return False
    if msg.text and st.startswith(("igc:", "igt:")):
        _run(context, uid, _words(context.bot, uid, st, msg.text))
        return True
    m = media_of(msg)
    if not m:
        if msg.text and re.match(rf"\s*{_DO}\s", msg.text, re.I) and route(msg.text)[0]:
            await say(context.bot, uid, T.IG_NEED_MEDIA)
            return True
        return False
    key = (uid, group or msg.message_id)
    if key in _skip:
        return False
    if key not in _albums:
        ours = route(msg.caption or "")[0]
        draft = posts.draft_of(uid)
        waits = draft and not draft["photo"] and time.time() - draft["created"] < 3600 and msg.photo  # фото до поста, який уже готуємо
        if not ours and (posts.PUB.match(msg.caption or "") or msg.forward_origin or waits):
            if len(_skip) > 500:
                _skip.clear()
            _skip.add(key)
            return False
        _albums[key] = []
        _run(context, uid, _collect(context.bot, uid, key))
    _albums[key].append((m, msg.caption or "", msg.caption_html if msg.caption else ""))
    return True


def _run(context, uid, coro):
    """Довга робота окремо, щоб покупчині не чекали. Поки вона триває, «+» нічого не публікує."""
    _busy[uid] = _busy.get(uid, 0) + 1

    async def work():
        try:
            await coro
        except Exception as e:
            log.exception("instagram")
            await say(context.bot, uid, T.IG_FAIL.format(why=esc(_safe(e)[:150]) or T.IG_WHY_UNKNOWN))
        finally:
            _busy[uid] -= 1
    context.application.create_task(work())


async def _collect(bot, uid, key):
    n = -1
    while n != len(_albums[key]):
        n = len(_albums[key])
        await asyncio.sleep(ALBUM_WAIT if isinstance(key[1], str) else 0)
    got = _albums.pop(key)
    items = [g[0] for g in got][:10]
    text, rich = next(((g[1], g[2]) for g in got if g[1]), ("", ""))
    ours, text = route(text)
    with db.conn() as c:
        pid = c.execute("INSERT INTO igposts (owner, items, caption, html, status, created) VALUES (?,?,?,?,'ask',?)",
                        (uid, json.dumps(items), text, rich, int(time.time()))).lastrowid
    if ours or any(i["k"] == "video" for i in items):  # відео в канал агент не ставить, тож питати нема про що
        return await prepare(bot, uid, pid)
    await say(bot, uid, T.IG_WHERE, kb([[(T.BTN_IG, f"ig:in:{pid}"), (T.BTN_IG_CHANNEL, f"ig:ch:{pid}")], [(T.BTN_IG_NO, f"ig:no:{pid}:0")]]))


async def prepare(bot, uid, pid):
    if not move(pid, "ask", "draft"):
        return await say(bot, uid, T.P_DONE_ALREADY)
    await say(bot, uid, T.IG_WAIT)
    try:
        items = await fetch(bot, json.loads(row(pid)["items"]))
    except IGError as e:
        move(pid, "draft", "cancelled")
        return await say(bot, uid, T.IG_CANT_TAKE.format(why=e))
    change(pid, items=json.dumps(items))
    await preview(bot, uid, pid)


async def to_channel(bot, uid, pid):
    p = row(pid)
    if not move(pid, "ask", "cancelled"):
        return await say(bot, uid, T.P_DONE_ALREADY)
    items = json.loads(p["items"])
    if items[0].get("doc"):
        return await say(bot, uid, T.P_ONLY_PHOTO)
    if not posts.chats():
        return await say(bot, uid, T.P_NO_CHATS)
    if len(items) > 1:
        await say(bot, uid, T.P_ONE_PHOTO)
    db.kv(f"pub_photo:{uid}", json.dumps([items[0]["fid"], int(time.time())]))
    await posts.new_with_text(bot, uid, posts.clean(p["html"]))


# ================== прев'ю ==================

def problems(p):
    out = []
    n = len(p["caption"].encode("utf-16-le")) // 2
    if n > CAPTION:
        out.append(T.IG_LONG.format(n=n))
    if len(re.findall(r"#\w+", p["caption"])) > TAGS:
        out.append(T.IG_TAGS)
    if p["at"] and p["at"] < time.time() + 60:
        out.append(T.IG_PAST)
    if any(not os.path.isfile(os.path.join(DIR, i.get("f") or "-")) for i in json.loads(p["items"])):
        out.append(T.IG_FILES_GONE)
    return out


async def show_media(bot, uid, items):
    """Показуємо саме ті файли, які підуть в Instagram, разом із доданими полями."""
    k, files = {"read_timeout": 90, "write_timeout": 90}, []
    try:
        for i in items:
            files.append(open(os.path.join(DIR, i["f"]), "rb"))
        if len(items) > 1:
            await bot.send_media_group(uid, [(InputMediaVideo if i["k"] == "video" else InputMediaPhoto)(f) for i, f in zip(items, files)], **k)
        elif items[0]["k"] == "video":
            await bot.send_video(uid, files[0], **k)
        else:
            await bot.send_photo(uid, files[0], **k)
    finally:
        for f in files:
            f.close()


async def preview(bot, uid, pid, media=True):
    p = row(pid)
    if not p or p["status"] != "draft":
        return await say(bot, uid, T.P_DONE_ALREADY)
    items, bad = json.loads(p["items"]), problems(p)
    if media and T.IG_FILES_GONE not in bad:
        await show_media(bot, uid, items)
    try:
        name = "@" + str((await account()).get("username") or T.IG_NAME).lstrip("@")
    except IGError as e:
        name = "@" + T.IG_NAME
        bad.append(str(e))
    if not config.PUBLIC_URL:
        bad.append(T.IG_NO_URL)
    extra = "".join(f"\n\n⚠️ {b[0].upper()}{b[1:]}" for b in bad)
    tag = f"{pid}:{p['rev']}"
    if p["at"]:
        btns = [[(T.BTN_IG_PLAN, f"ig:ok:{tag}")], [(T.BTN_IG_TIME, f"ig:time:{tag}"), (T.BTN_IG_NOW, f"ig:now:{tag}")]]
    else:
        btns = [[(T.BTN_IG_NOW, f"ig:ok:{tag}")], [(T.BTN_IG_LATER, f"ig:time:{tag}")]]
    btns += [[(T.BTN_IG_TEXT, f"ig:text:{tag}"), (T.BTN_IG_NO, f"ig:no:{tag}")]]
    state(uid, "" if p["caption"] else f"igc:{pid}:auto")  # без опису: наступний текст стане описом
    cap = f"<blockquote expandable>{esc(p['caption'][:3000])}</blockquote>" if p["caption"] else T.IG_NO_CAPTION
    m = await say(bot, uid, T.IG_PREVIEW.format(name=esc(name), what=what(items), when=posts.when_text(p["at"]) if p["at"] else T.P_NOW,
                                                caption=cap, extra=extra, plus="" if bad else T.IG_PLUS_PLAN if p["at"] else T.IG_PLUS), kb(btns))
    db.kv(f"ig_pv:{uid}", json.dumps([pid, p["rev"], int(time.time()), m.message_id]))


def when(text, now):
    """Дата й час за Києвом: «завтра 19:00», «29.12 о 10», «у п'ятницю 7 вечора», «19:30»."""
    m = re.fullmatch(r"\s*(?:(?:о|об|на)\s+)?(\d{1,2})[:.](\d{2})\s*", text)
    if m:
        if int(m[1]) > 23 or int(m[2]) > 59:
            return None
        d = now.replace(hour=int(m[1]), minute=int(m[2]), second=0, microsecond=0)
        return int((d if d > now else d + timedelta(days=1)).timestamp())
    ts, rest = posts.find_when(text, now)
    if ts and re.search(r"\b(?:вечора|вечером|дня)\b", rest, re.I) and datetime.fromtimestamp(ts, config.TZ).hour < 12:
        ts += 12 * 3600
    return ts


async def _words(bot, uid, st, text):
    """Власниця написала опис або час."""
    pid = int(st.split(":")[1])
    p = row(pid)
    if not p or p["status"] != "draft" or p["owner"] != uid:
        state(uid, "")
        return await say(bot, uid, T.P_DONE_ALREADY)
    if st.startswith("igc:"):
        change(pid, caption=text.strip())
        return await preview(bot, uid, pid, media=False)
    ts = when(text, datetime.now(config.TZ))
    if not ts:
        return await say(bot, uid, T.IG_TIME_BAD)
    if ts < time.time() + 120:
        return await say(bot, uid, T.IG_PAST)
    change(pid, at=ts)
    await preview(bot, uid, pid, media=False)


def latest(uid):
    """Прев'ю Instagram, якщо саме його власниця бачила останнім."""
    pv, other = json.loads(db.kv(f"ig_pv:{uid}") or "null"), posts.seen(uid)
    if not pv or state(uid).startswith("pub:") or (other and other[2] > pv[2]):
        return None
    p = row(pv[0])
    return pv if p and p["status"] == "draft" and p["owner"] == uid else None


def plus(context, uid):
    """«+» підтверджує прев'ю Instagram, якщо воно останнє. False: плюс стосується не Instagram."""
    if _busy.get(uid):
        context.application.create_task(say(context.bot, uid, T.P_PLUS_EARLY))
        return True
    pv = latest(uid)
    if not pv:
        return False
    if state(uid).startswith("igt:"):  # чекаємо час: плюс зараз опублікував би одразу
        context.application.create_task(say(context.bot, uid, T.IG_TIME_ASK))
        return True

    async def work():
        p = row(pv[0])
        if p["rev"] != pv[1] or time.time() - pv[2] > 3600:
            await say(context.bot, uid, T.P_PLUS_AGAIN)
            return await preview(context.bot, uid, p["id"])
        await approve(context.bot, uid, p, pv[3])
    _run(context, uid, work())
    return True


# ================== кнопки ==================

async def on_callback(context, q, uid, data):
    bot, parts = context.bot, data.split(":")
    act = parts[1]
    if act == "show":
        return _run(context, uid, show(bot, uid))
    p = row(int(parts[2]))
    if not p or p["owner"] != uid:
        return await say(bot, uid, T.P_DONE_ALREADY)
    pid, mid = p["id"], q.message.message_id
    if act == "in":
        await posts._no_buttons(bot, uid, mid)
        return _run(context, uid, prepare(bot, uid, pid))
    if act == "ch":
        await posts._no_buttons(bot, uid, mid)
        return await to_channel(bot, uid, pid)
    if act == "del":
        await posts._no_buttons(bot, uid, mid)
        return _run(context, uid, unplan(bot, uid, p))
    if act == "again":
        if not move(pid, p["status"], "draft") if p["status"] in ("failed", "unsure") else True:
            return await say(bot, uid, T.P_DONE_ALREADY)
        change(pid, at=p["at"] if p["at"] > time.time() + 120 else 0)
        await posts._no_buttons(bot, uid, mid)
        return _run(context, uid, preview(bot, uid, pid))
    if act == "no":
        if not (move(pid, "draft", "cancelled") or move(pid, "ask", "cancelled")):
            return await say(bot, uid, T.P_DONE_ALREADY)
        if state(uid).startswith((f"igc:{pid}", f"igt:{pid}")):
            state(uid, "")
        drop_files(json.loads(p["items"]))
        await posts._no_buttons(bot, uid, mid)
        return await say(bot, uid, T.P_CANCELLED)
    if p["status"] != "draft":
        return await say(bot, uid, T.P_DONE_ALREADY)
    if int(parts[3]) != p["rev"]:
        return await say(bot, uid, T.P_OLD)
    if act == "text":
        state(uid, f"igc:{pid}")
        await say(bot, uid, T.IG_TEXT_ASK)
        if p["caption"]:  # щоб зручно скопіювати й виправити
            await bot.send_message(uid, p["caption"][:4096])
    elif act == "time":
        state(uid, f"igt:{pid}")
        await say(bot, uid, T.IG_TIME_ASK)
    elif act in ("ok", "now"):
        if act == "now" and p["at"]:
            change(pid, at=0)
            p = row(pid)
        _run(context, uid, approve(bot, uid, p, mid))


async def approve(bot, uid, p, mid):
    """Власниця підтвердила саме це прев'ю."""
    pid, bad = p["id"], problems(p)
    if bad or not config.PUBLIC_URL:
        return await say(bot, uid, T.IG_FAIL.format(why=bad[0] if bad else T.IG_NO_URL))
    old = p["zid"] if not p["ikey"] else ""  # попередня спроба точно не вийшла: прибираємо її в Zernio, щоб не завадила новій
    if not move(pid, "draft", "sending", p["rev"], sent_at=int(time.time()), ikey=p["ikey"] or uuid.uuid4().hex, zid=""):
        return await say(bot, uid, T.P_DONE_ALREADY)
    if state(uid).startswith((f"igc:{pid}", f"igt:{pid}")):
        state(uid, "")
    await posts._no_buttons(bot, uid, mid)
    await say(bot, uid, T.IG_PLANNING if p["at"] else T.IG_SENDING)
    if old:
        try:
            await call("DELETE", f"/posts/{old}")
        except (httpx.HTTPError, IGError):
            pass
    await publish(bot, row(pid))


# ================== публікація ==================

async def tell(bot, uid, text, markup=None):
    """Результат публікації: якщо зв'язок із Telegram моргнув, пробуємо ще."""
    for i in range(4):
        try:
            return await say(bot, uid, text, markup)
        except TelegramError as e:
            log.warning("tell: %s", e)
            await asyncio.sleep(5 * (i + 1))


async def publish(bot, p):
    """Пост у стані sending: віддаємо його Zernio і чекаємо результат."""
    pid = p["id"]
    if pid in _active:
        return
    _active.add(pid)
    try:
        acc = await account()
        if not await reachable([i["f"] for i in json.loads(p["items"])]):
            raise IGError(T.IG_URL_DEAD)
        got = await create(p, acc)
        zid = got["_id"]
        with db.conn() as c:
            c.execute("UPDATE igposts SET zid=? WHERE id=?", (zid, pid))
        p["zid"] = zid
        end = time.monotonic() + 300
        while not await settle(bot, p, got):
            if time.monotonic() > end:
                return await tell(bot, p["owner"], T.IG_SLOW)  # далі стежить job
            await asyncio.sleep(5)
            try:
                got = await get_post(zid) or {"status": "cancelled"}
            except (httpx.HTTPError, IGError):
                pass
    except IGError as e:
        await fail(bot, p, str(e), e.unsure)
    except httpx.HTTPError as e:
        log.warning("publish %s: %s", pid, type(e).__name__)
        await fail(bot, p, T.IG_WHY_ZERNIO, True)
    finally:
        _active.discard(pid)


async def fail(bot, p, text, unsure=False):
    """Одне коротке повідомлення. Сам агент не повторює: лише за кнопкою."""
    keep = {} if unsure else {"ikey": ""}  # невідомо, чи вийшло: повтор піде з тим самим ключем і дубля не дасть
    if move(p["id"], p["status"], "unsure" if unsure else "failed", **keep):
        await tell(bot, p["owner"], (T.IG_UNSURE if unsure else T.IG_FAIL).format(why=text), kb([[(T.BTN_IG_AGAIN, f"ig:again:{p['id']}")]]))


async def settle(bot, p, got):
    """True, коли результат відомий і власниці про нього сказано."""
    st, url, err = look(got)
    pid = p["id"]
    if st == "published":
        if not url and time.time() - max(p["sent_at"], p["at"]) < 90:
            return False  # посилання з'являється трохи пізніше за сам пост
        if move(pid, p["status"], "published", url=url, sent_at=int(time.time())):
            drop_files(json.loads(p["items"]))
            await tell(bot, p["owner"], T.IG_SENT.format(link=esc(url)) if url else T.IG_SENT_NO_LINK)
        return True
    if st in ("failed", "cancelled", "draft"):
        await fail(bot, p, why(err) if err else T.IG_WHY_UNKNOWN)
        return True
    if p["status"] == "sending" and p["at"] and st == "scheduled":
        if move(pid, "sending", "scheduled"):
            await tell(bot, p["owner"], T.IG_SCHEDULED.format(when=posts.when_text(p["at"])))
        return True
    return False


async def unplan(bot, uid, p):
    if p["status"] != "scheduled":
        return await say(bot, uid, T.P_DONE_ALREADY)
    try:
        code, d = await call("DELETE", f"/posts/{p['zid']}")
    except (httpx.HTTPError, IGError):
        return await say(bot, uid, T.IG_UNPLAN_FAIL)
    if code >= 400 and code != 404:
        return await say(bot, uid, T.IG_UNPLAN_FAIL)
    if move(p["id"], "scheduled", "cancelled"):
        drop_files(json.loads(p["items"]))
        await say(bot, uid, T.IG_UNPLANNED)


async def job(context):
    """Щохвилини: чим закінчились заплановані й перервані публікації."""
    now, bot = time.time(), context.bot
    for p in rows("sending", "scheduled"):
        if p["id"] in _active or (p["status"] == "scheduled" and p["at"] > now):
            continue
        try:
            if not p["zid"]:  # агент перезапустився, не дочекавшись Zernio
                if now - p["sent_at"] < RESUME and not (p["at"] and p["at"] < now):
                    context.application.create_task(publish(bot, p))
                else:
                    await fail(bot, p, T.IG_WHY_RESTART, True)
                continue
            got = await get_post(p["zid"])
            if got is None:
                if move(p["id"], p["status"], "cancelled"):
                    await tell(bot, p["owner"], T.IG_GONE)
                continue
            if not await settle(bot, p, got):
                new = _ts(got.get("scheduledFor"))
                if p["status"] == "scheduled" and new and new > now and look(got)[0] == "scheduled":  # час змінили в самому Zernio
                    with db.conn() as c:
                        c.execute("UPDATE igposts SET at=? WHERE id=?", (new, p["id"]))
                elif now - max(p["at"], p["sent_at"]) > GIVE_UP:
                    await fail(bot, p, T.IG_WHY_ZERNIO, True)
        except (httpx.HTTPError, IGError) as e:
            log.warning("follow %s: %s", p["id"], type(e).__name__)
            if now - max(p["at"], p["sent_at"]) > GIVE_UP:
                await fail(bot, p, T.IG_WHY_ZERNIO, True)


async def clean_job(context):
    """Прибирає з диска файли, які вже не потрібні: чернеткам даємо 3 дні."""
    old = int(time.time()) - 3 * 86400
    with db.conn() as c:
        c.execute("UPDATE igposts SET status='expired' WHERE status IN ('ask','draft','failed','unsure') AND MAX(created, sent_at)<?", (old,))
    need = {i.get("f") for p in rows("draft", "sending", "scheduled", "failed", "unsure") for i in json.loads(p["items"])}
    for name in os.listdir(DIR) if os.path.isdir(DIR) else []:
        path = os.path.join(DIR, name)
        try:
            if NAME.fullmatch(name) and name not in need and time.time() - os.path.getmtime(path) > 3600:
                os.remove(path)
        except OSError:
            pass


# ================== /instagram ==================

def _ts(s):
    try:
        d = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        return int((d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp())
    except ValueError:
        return 0


async def cmd(update, context):
    u = update.effective_user
    if u and config.is_admin(u.id):
        _run(context, u.id, show(context.bot, u.id))


async def _list(**params):
    try:
        code, d = await call("GET", "/posts", params={"platform": "instagram", **params})
        return d.get("posts") or [] if code == 200 else []
    except (httpx.HTTPError, IGError):
        return []


async def show(bot, uid):
    out, linked = [], False
    try:
        a = await account()
        linked = True
        out.append(T.IG_ST_OK.format(name=esc(str(a.get("username") or "").lstrip("@"))))
    except IGError as e:
        out.append(T.IG_ST_BAD.format(why=e))
    if not config.PUBLIC_URL:
        out.append(f"⚠️ {T.IG_NO_URL[0].upper()}{T.IG_NO_URL[1:]}")
    elif not await reachable():
        out.append(f"⚠️ {T.IG_URL_DEAD[0].upper()}{T.IG_URL_DEAD[1:]}")
    else:
        out.append(T.IG_ST_URL)
    last = max(rows("published"), key=lambda p: p["sent_at"], default=None)
    last = (last["sent_at"], last["url"], last["caption"]) if last else None
    there = [] if not linked else await _list(status="scheduled", sortBy="scheduled-asc", limit=20)
    if not last and linked:  # публікували не через агента
        got = await _list(status="published", sortBy="created-desc", limit=1)
        if got:
            last = (_ts(got[0].get("publishedAt") or got[0].get("scheduledFor") or got[0].get("createdAt")), look(got[0])[1], got[0].get("content") or "")
    out.append(T.IG_ST_LAST.format(when=posts.when_text(last[0]) if last[0] else "", text=esc(last[2][:80] or T.IG_NO_TEXT), link=esc(last[1])).strip()
               if last else T.IG_ST_NO_LAST)
    mine = rows("scheduled")
    plan = [(p["at"], p["caption"], p["id"] if p["owner"] == uid else 0) for p in mine]
    known = {p["zid"] for p in mine}
    plan += [(_ts(g.get("scheduledFor")), g.get("content") or "", 0) for g in there if g.get("_id") not in known]
    lines, btns = [], []
    for n, (at, text, pid) in enumerate(sorted(plan)[:20], 1):
        lines.append(f"{n}. <b>{posts.when_text(at)}</b>\n{esc(text[:80] or T.IG_NO_TEXT)}")
        if pid:
            btns.append((T.BTN_IG_DEL.format(n=n), f"ig:del:{pid}"))
    out.append(T.IG_ST_PLAN.format(rows="\n\n".join(lines)) if lines else T.IG_ST_NO_PLAN)
    await say(bot, uid, "\n\n".join(out), kb([btns[i:i + 2] for i in range(0, len(btns), 2)] + [[(T.BTN_HOME, "home")]]))


def add_handlers(app):
    serve()
    app.job_queue.run_repeating(job, interval=60, first=20)
    app.job_queue.run_repeating(clean_job, interval=6 * 3600, first=300)
