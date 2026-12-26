"""Пости в групи й канал за словом власниці: підключення, прев'ю, фото, опитування, час, публікація.
Головне правило: пост виходить ТІЛЬКИ після «✅ Опублікувати» під останнім прев'ю (кнопка пам'ятає номер правки)."""
import asyncio
import difflib
import html
import json
import logging
import re
import time
from datetime import datetime, timedelta
from html.parser import HTMLParser

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.error import BadRequest, ChatMigrated, Forbidden, NetworkError, RetryAfter, TelegramError
from telegram.ext import ChatMemberHandler, MessageHandler, filters

import ai
import config
import db
import texts as T

log = logging.getLogger("agent.posts")
HTML = ParseMode.HTML
LATE = 3600        # заплановане із запізненням понад годину саме не виходить
on_task = None     # функція з bot.py для завдань голосом
_busy = {}         # скільки прев'ю власниці зараз готується: «+» у цю мить нічого не публікує
_locks = {}        # повідомлення однієї власниці обробляємо по черзі


# ================== база ==================

def setup(path=None):
    with db.conn(path) as c:
        c.execute("CREATE TABLE IF NOT EXISTS chats (chat_id INTEGER PRIMARY KEY, title TEXT, type TEXT, need TEXT DEFAULT '', at INTEGER)")
        c.execute("""CREATE TABLE IF NOT EXISTS posts (id INTEGER PRIMARY KEY AUTOINCREMENT, owner INTEGER, chat_id INTEGER,
            text TEXT DEFAULT '', photo TEXT DEFAULT '', poll TEXT DEFAULT '', at INTEGER DEFAULT 0, rev INTEGER DEFAULT 0,
            status TEXT DEFAULT 'draft', created INTEGER, sent_at INTEGER)""")
        if "sent_at" not in [r[1] for r in c.execute("PRAGMA table_info(posts)").fetchall()]:
            c.execute("ALTER TABLE posts ADD COLUMN sent_at INTEGER")


def chats():
    with db.conn() as c:
        return [dict(r) for r in c.execute("SELECT * FROM chats ORDER BY title").fetchall()]


def chat_row(cid):
    with db.conn() as c:
        r = c.execute("SELECT * FROM chats WHERE chat_id=?", (cid,)).fetchone()
    return dict(r) if r else None


def save_chat(chat, need=""):
    with db.conn() as c:
        c.execute("INSERT OR REPLACE INTO chats (chat_id, title, type, need, at) VALUES (?,?,?,?,?)",
                  (chat.id, chat.title or str(chat.id), chat.type, need, int(time.time())))


def drop_chat(cid):
    with db.conn() as c:
        c.execute("DELETE FROM chats WHERE chat_id=?", (cid,))


def post(pid):
    with db.conn() as c:
        r = c.execute("SELECT * FROM posts WHERE id=?", (pid,)).fetchone()
    return dict(r) if r else None


def new_post(uid, **f):
    with db.conn() as c:
        cur = c.execute("INSERT INTO posts (owner, created) VALUES (?,?)", (uid, int(time.time())))
        pid = cur.lastrowid
    change(pid, **f)
    return pid


def change(pid, **f):
    """Змінює чернетку і збільшує номер правки: старі кнопки перестають діяти. False, якщо це вже не чернетка."""
    sets = "".join(f"{k}=?, " for k in f)
    with db.conn() as c:
        return c.execute(f"UPDATE posts SET {sets}rev=rev+1 WHERE id=? AND status='draft'", (*f.values(), pid)).rowcount == 1


def move(pid, old, new, rev=None):
    """Переводить пост з одного стану в інший рівно один раз: подвійне натискання не дасть двох постів."""
    with db.conn() as c:
        q, a = "UPDATE posts SET status=? WHERE id=? AND status=?", [new, pid, old]
        if rev is not None:
            q, a = q + " AND rev=?", a + [rev]
        return c.execute(q, a).rowcount == 1


def scheduled():
    with db.conn() as c:
        return [dict(r) for r in c.execute("SELECT * FROM posts WHERE status='scheduled' ORDER BY at, id").fetchall()]


def state(uid, value=None):
    return (db.kv(f"st:{uid}") or "") if value is None else db.kv(f"st:{uid}", value)


# ================== дрібниці ==================

def esc(s):
    return html.escape(str(s or ""), quote=False)


def kb(rows):
    return InlineKeyboardMarkup([[InlineKeyboardButton(t, callback_data=d) for t, d in r] for r in rows])


async def say(bot, uid, text, markup=None):
    return await bot.send_message(uid, text, parse_mode=HTML, reply_markup=markup, disable_web_page_preview=True)


async def tell_owners(bot, text, markup=None):
    """Повертає, скільком власницям дійшло."""
    ok = 0
    for a in config.ADMIN_IDS:
        try:
            await say(bot, a, text, markup)
            ok += 1
        except TelegramError as e:
            log.warning("owner %s: %s", a, e)
    return ok


async def tell_main(bot, text):
    try:
        await say(bot, config.MAIN_ID, text)
    except TelegramError as e:
        log.warning("main owner: %s", e)


def title_of(cid):
    return esc((chat_row(cid) or {}).get("title") or cid)


def when_text(ts):
    if not ts:
        return T.P_NOW
    d, today = datetime.fromtimestamp(ts, config.TZ), datetime.now(config.TZ).date()
    near = {0: "сьогодні, ", 1: "завтра, "}.get((d.date() - today).days, "")
    return f"{near}{d:%d.%m.%Y} о {d:%H:%M} ({T.WEEKDAYS[d.weekday()]})"


TAGS = {"b": "b", "strong": "b", "i": "i", "em": "i", "u": "u", "ins": "u", "s": "s", "del": "s", "strike": "s",
        "a": "a", "blockquote": "blockquote", "code": "code", "pre": "pre", "tg-spoiler": "tg-spoiler"}


class _Clean(HTMLParser):
    """Лишає тільки теги, які розуміє Telegram, закриває незакриті, прибирає довге тире."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out, self.open, self.plain = [], [], []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag in ("br", "p"):
            return self.handle_data("\n")
        if tag == "span" and a.get("class") == "tg-spoiler":
            tag = "tg-spoiler"
        t = TAGS.get(tag)
        if not t or t in self.open:
            return
        extra = ""
        if t == "a":
            href = a.get("href") or ""
            if not re.match(r"(https?|tg|mailto|tel):", href):
                return
            extra = f' href="{html.escape(href)}"'
        if t == "blockquote" and "expandable" in a:
            extra = " expandable"
        self.open.append(t)
        self.out.append(f"<{t}{extra}>")

    def handle_endtag(self, tag):
        t = "tg-spoiler" if tag == "span" else TAGS.get(tag)
        if t not in self.open:
            return
        again = []
        while True:
            x = self.open.pop()
            self.out.append(f"</{x}>")
            if x == t:
                break
            if x != "a":
                again.append(x)
        for x in reversed(again):
            self.open.append(x)
            self.out.append(f"<{x}>")

    def handle_data(self, d):
        d = no_dash(d)
        self.plain.append(d)
        self.out.append(html.escape(d, quote=False))


def no_dash(s):
    return re.sub(r"[—–―]", "-", s or "")


def clean(text):
    p = _Clean()
    p.feed(text or "")
    p.close()
    while p.open:
        p.out.append(f"</{p.open.pop()}>")
    s = re.sub(r"<(\w[\w-]*)[^>]*></\1>", "", "".join(p.out))
    return re.sub(r"\n{3,}", "\n\n", s).strip()


def plain(text):
    p = _Clean()
    p.feed(text or "")
    p.close()
    return "".join(p.plain).strip()


def size(text):
    """Довжина так, як її рахує Telegram."""
    return len(plain(text).encode("utf-16-le")) // 2


def numbers(text):
    s = re.sub(r"(?<=\d)[ \u00a0\u202f](?=\d{3}(?!\d))", "", plain(text))
    return set(re.findall(r"\d+(?:[.,:]\d+)*", s))


def odd_numbers(source, result, allow_missing=False):
    """Цифри, яких не було у власниці, і великі (ціни), які зникли."""
    a, b = numbers(source), numbers(result)
    lost = set() if allow_missing else {n for n in a - b if n.isdigit() and len(n) >= 3 and not re.match(r"20\d\d$", n)}
    return sorted(b - a) + sorted(lost)


# ================== команди без ШІ (запасний шлях) ==================

PLUS = re.compile(r"\s*(?:\+|➕|плюс|плюсик)\s*[.!]?\s*", re.I)
PUB = re.compile(r"\s*(?:будь ласка[, ]+)?(?:опублікуй\w*|опублікувати|опубликуй\w*|запости\w*|запостити)\b", re.I)
POLL = re.compile(r"\s*(?:і |та )?(?:зроби|додай|створи|зробіть|додайте)\s+(?:до \w+ )?(?:опитування|опрос)\b\s*:?", re.I)
DAYS = {"сьогодні": 0, "сегодня": 0, "завтра": 1, "післязавтра": 2, "послезавтра": 2}
WEEK = ["понеділ", "вівтор", "серед", "четвер", "п.?ятниц", "субот", "неділ"]
_DAY = (r"(?P<d>сьогодні|сегодня|післязавтра|послезавтра|завтра|\d{1,2}\.\d{1,2}(?:\.\d{4})?|(?:у|в)\s+(?:"
        + "|".join(WEEK) + r")\w*)")
_TIME = r"(?:(?:о|об|в|у|на)\s+)?(?P<h>\d{1,2})(?:[:.](?P<m>\d{2}))?(?!\d|[.:]\d|\s*(?:грн|шт|см|%))"
WHEN = re.compile(rf"(?<!\w){_DAY}[\s,]+{_TIME}|(?<!\w)(?:о|об)\s+(?P<h2>\d{{1,2}})[:.](?P<m2>\d{{2}})(?!\d)", re.I)


def find_when(text, now):
    """(час або None, текст без часу)"""
    m = WHEN.search(text)
    if not m:
        return None, text
    h, mi = int(m["h"] or m["h2"]), int(m["m"] or m["m2"] or 0)
    day, w = now, (m["d"] or "").lower()
    if h > 23 or mi > 59:
        return None, text
    try:
        if w in DAYS:
            day = now + timedelta(days=DAYS[w])
        elif w[:1].isdigit():
            p = [int(x) for x in w.split(".")]
            day = now.replace(year=p[2] if len(p) > 2 else now.year, month=p[1], day=p[0])
            if len(p) < 3 and day.date() < now.date():
                day = day.replace(year=now.year + 1)
        elif w:
            i = next(i for i, x in enumerate(WEEK) if re.search(x, w))
            day = now + timedelta(days=(i - now.weekday()) % 7)
            if (day.date() == now.date()) and (h, mi) <= (now.hour, now.minute):
                day += timedelta(days=7)
        d = day.replace(hour=h, minute=mi, second=0, microsecond=0)
    except ValueError:
        return None, text
    rest = re.sub(r"\s{2,}", " ", text[:m.start()] + " " + text[m.end():]).strip(" ,.;")
    return int(d.timestamp()), rest


def find_poll(text):
    """«питання? варіант, варіант» або питання і варіанти з нового рядка"""
    lines = [x.strip(" -•*\t") for x in text.strip().split("\n") if x.strip(" -•*\t")]
    if len(lines) > 2:
        q, opts = lines[0], lines[1:]
    else:
        q, _, rest = text.strip().partition("?")
        q, opts = q + "?", [x.strip(" .-\n") for x in re.split(r"[,;/\n]| або ", rest)]
    return {"question": q, "options": [o for o in opts if o], "multiple": False}


def simple_parse(raw, has_draft, now):
    """Розбір без ШІ: слова власниці лишаються точно як є."""
    d = {"action": "edit", "group": None, "text": None, "poll": None, "when": None}
    txt = plain(raw)
    m = PUB.match(txt)
    if m:
        cut = re.search(r":(?!\d)", txt)
        head = txt[m.end():cut.start() if cut else len(txt)]
        ts, head = find_when(head, now)
        g = re.match(r"\s*(?:[ув]|на)\s+(.+)", head, re.I | re.S)
        name = re.sub(r"^(?:груп[уі]|канал[іу]?)\s+", "", g[1].strip(), flags=re.I) if g else ""
        d["group"] = name.strip(" «»\"',.") or None
        d["when"] = ts or ("now" if re.search(r"\b(одразу|зараз)\b", head, re.I) else None)
        if d["when"] == "now":
            d["group"] = None if re.fullmatch(r"(одразу|зараз)", (d["group"] or "зараз"), re.I) else d["group"]
        # тільки час без групи і тексту стосується поточного поста
        d["action"] = "edit" if has_draft and not d["group"] and not cut else "new"
        raw = raw[re.search(r":(?!\d)(?!//)", raw).end():] if cut and re.search(r":(?!\d)(?!//)", raw) else ""
        txt = plain(raw)
    p = POLL.search(txt)
    if p and (p.start() == 0 or m):
        d["poll"] = find_poll(txt[p.end():])
        raw = html.escape(txt[:p.start()], quote=False) if p.start() else ""
    elif not m and has_draft:
        if re.fullmatch(r"\s*(одразу|зараз)\W*", txt, re.I):
            d["when"] = "now"
            return d
        ts, rest = find_when(txt, now)
        if ts and len(rest) < 15:
            d["when"] = ts
            return d
    if raw.strip():
        d["text"] = raw
    return d


def match_group(name, rows):
    """Знаходить групу за назвою, і неточною теж. Повертає список варіантів: один означає впевнено."""
    def norm(s):
        return re.sub(r"[^\w]+", " ", (s or "").casefold()).strip()
    n = norm(name)
    if not n:
        return rows
    same = [r for r in rows if norm(r["title"]) == n]
    if same:
        return same
    part = [r for r in rows if n in norm(r["title"]) or (norm(r["title"]) and norm(r["title"]) in n)]
    if part:
        return part
    near = [(difflib.SequenceMatcher(None, n, norm(r["title"])).ratio(), r) for r in rows]
    good = sorted([x for x in near if x[0] >= 0.7], key=lambda x: -x[0])
    if good and (len(good) == 1 or good[0][0] - good[1][0] > 0.15):
        return [good[0][1]]
    return []


# ================== підключення і права ==================

def need_of(member, chat_type):
    """Якого права бракує. Порожньо, якщо все гаразд."""
    if member.status == "creator":
        return ""
    if member.status != "administrator":
        return T.RIGHT_ADMIN
    if chat_type == "channel" and not getattr(member, "can_post_messages", False):
        return T.RIGHT_POST
    return ""


async def check(bot, chat):
    return need_of(await bot.get_chat_member(chat.id, bot.id), chat.type)


async def connect(bot, chat, need):
    old = chat_row(chat.id)
    save_chat(chat, need)
    t = esc(chat.title)
    if not old:
        await tell_owners(bot, T.PG_CONNECTED.format(title=t) + (T.PG_GROUP_ON if chat.type != "channel" else "")
                          + ("\n\n" + T.PG_NEED.format(title=t, need=need) if need else ""))
    elif need and need != old["need"]:
        await tell_owners(bot, T.PG_NEED.format(title=t, need=need))
    elif old["need"] and not need:
        await tell_owners(bot, T.PG_RIGHTS_OK.format(title=t))


async def on_my_member(update, context):
    """Telegram повідомляє, що права агента в групі чи каналі змінились."""
    ch = update.my_chat_member
    chat, new, who = ch.chat, ch.new_chat_member, ch.from_user
    if chat.type == "private":  # людина зупинила агента або повернулась: для /stats і розсилки
        db.set_blocked(chat.id, 1 if new.status == "kicked" else 0)
        return
    known = chat_row(chat.id)
    if new.status == "administrator":
        need = need_of(new, chat.type)
        if known or config.is_admin(who.id):
            await connect(context.bot, chat, need)
        elif db.kv(f"stranger:{chat.id}") != "1":
            db.kv(f"stranger:{chat.id}", "1")
            name = esc(who.full_name) + (f" (@{who.username})" if who.username else "")
            await tell_owners(context.bot, T.PG_STRANGER.format(title=esc(chat.title), who=name),
                              kb([[(T.BTN_POST_CONNECT, f"pb:conn:{chat.id}")]]))
    elif known:
        drop_chat(chat.id)
        await tell_owners(context.bot, T.PG_DISCONNECTED.format(title=esc(chat.title)))
    elif new.status == "member" and config.is_admin(who.id):
        await tell_owners(context.bot, T.PG_NOT_ADMIN.format(title=esc(chat.title), need=T.RIGHT_ADMIN[0].upper() + T.RIGHT_ADMIN[1:]))


async def connect_by_id(bot, uid, cid):
    """Для чату, де агент уже адміністратор: переслано пост або власниця підтвердила."""
    try:
        chat = await bot.get_chat(cid)
        need = await check(bot, chat)
    except TelegramError as e:
        log.info("connect %s: %s", cid, e)
        return None
    if need == T.RIGHT_ADMIN:
        return False
    fresh = not chat_row(cid)
    await connect(bot, chat, need)
    if not fresh:
        await say(bot, uid, T.PG_CONNECTED.format(title=esc(chat.title)))
    return True


async def on_migrate(update, context):
    """Мала група стала великою: Telegram дає їй новий ID."""
    m = update.effective_message
    if m and m.migrate_to_chat_id:
        migrate(m.chat_id, m.migrate_to_chat_id)


def migrate(old, new):
    with db.conn() as c:
        if c.execute("SELECT 1 FROM chats WHERE chat_id=?", (new,)).fetchone():
            c.execute("DELETE FROM chats WHERE chat_id=?", (old,))
        else:
            c.execute("UPDATE chats SET chat_id=?, type='supergroup' WHERE chat_id=?", (new, old))
        c.execute("UPDATE posts SET chat_id=? WHERE chat_id=?", (new, old))


async def groups_cmd(update, context):
    uid = update.effective_user.id if update.effective_user else 0
    if not config.is_admin(uid) or not update.effective_message:
        return
    if update.effective_chat.type != "private":  # написала в самій групі: підключаємо її, відповідаємо в особисті
        if await connect_by_id(context.bot, uid, update.effective_chat.id) is False:
            await say(context.bot, uid, T.PG_NOT_ADMIN.format(title=esc(update.effective_chat.title), need=T.RIGHT_ADMIN[0].upper() + T.RIGHT_ADMIN[1:]))
        return
    await show_groups(context.bot, uid)


async def show_groups(bot, uid):
    rows = []
    for r in chats():
        need = r["need"]
        try:
            chat = await bot.get_chat(r["chat_id"])
            need = await check(bot, chat)
            save_chat(chat, need)
            r["title"] = chat.title
        except Forbidden:
            need = T.RIGHT_ADMIN
        except TelegramError as e:
            log.warning("grupy %s: %s", r["chat_id"], e)
        kind = "канал" if r["type"] == "channel" else "група"
        rows.append(f"{'⚠️' if need else '✅'} <b>{esc(r['title'])}</b> ({kind})\nID: <code>{r['chat_id']}</code>"
                    + (f"\n{need}" if need else ""))
    await say(bot, uid, T.PG_LIST.format(rows="\n\n".join(rows)) if rows else T.PG_LIST_EMPTY)


# ================== прев'ю ==================

def poll_ok(p):
    o = p.get("options") or []
    return (0 < len(p.get("question") or "") <= 300 and 2 <= len(o) <= 10 and len(set(o)) == len(o)
            and all(0 < len(x) <= 100 for x in o))


def ready(p):
    poll = json.loads(p["poll"]) if p["poll"] else None
    return bool(p["chat_id"] and (p["text"] or p["photo"] or poll) and size(p["text"]) <= 4096
                and (not poll or poll_ok(poll)) and (not p["at"] or p["at"] > time.time() - 60))


async def deliver_first(bot, chat_id, p):
    """Перше повідомлення поста: фото з підписом (до 1024 знаків) або текст."""
    if p["photo"]:
        return await bot.send_photo(chat_id, p["photo"], parse_mode=HTML,
                                    caption=(p["text"] or None) if size(p["text"]) <= 1024 else None)
    return await bot.send_message(chat_id, p["text"], parse_mode=HTML) if p["text"] else None


def has_tail(p):
    """Довгий текст під фото йде окремим повідомленням."""
    return bool(p["photo"]) and size(p["text"]) > 1024


async def preview(bot, uid, pid, note=""):
    p = post(pid)
    if not p or p["status"] != "draft":
        return
    state(uid, f"pub:{pid}")
    stop = [(T.BTN_POST_NO, f"pb:no:{pid}:{p['rev']}")]
    if not p["chat_id"]:
        rows = [[(r["title"][:50], f"pb:to:{pid}:{r['chat_id']}")] for r in chats()[:30]]
        return await say(bot, uid, T.P_WHICH + note, kb(rows + [stop]))
    if not (p["text"] or p["photo"] or p["poll"]):
        return await say(bot, uid, T.P_NEED_TEXT.format(title=title_of(p["chat_id"])) + note, kb([stop]))
    extra, n = "", size(p["text"])
    if n > 4096:
        extra += T.P_LONG.format(n=n)
    else:
        await deliver_first(bot, uid, p)
        if has_tail(p):
            await bot.send_message(uid, p["text"], parse_mode=HTML)
            extra += T.P_SPLIT
    if p["poll"]:
        q = json.loads(p["poll"])
        if poll_ok(q):
            extra += T.P_POLL.format(q=esc(q["question"]), opts="\n".join("○ " + esc(o) for o in q["options"]),
                                     after=T.P_POLL_AFTER if p["text"] or p["photo"] else "")
            extra += T.P_POLL_MULTI if q.get("multiple") else ""
        else:
            extra += T.P_POLL_BAD
    if p["at"] and p["at"] <= time.time() - 60:
        extra += T.P_PAST
    plus = "" if not ready(p) else T.P_PLUS_PLAN if p["at"] else T.P_PLUS
    m = await say(bot, uid, T.P_PREVIEW.format(title=title_of(p["chat_id"]), when=when_text(p["at"]), extra=extra + note, plus=plus),
              kb([[(T.BTN_POST_OK, f"pb:ok:{pid}:{p['rev']}")],
                  [(T.BTN_POST_EDIT, f"pb:edit:{pid}:{p['rev']}")], stop]))
    db.kv(f"pv:{uid}", json.dumps([pid, p["rev"], int(time.time()), m.message_id]))  # саме це прев'ю підтвердить «+»


# ================== слова власниці ==================

def draft_of(uid):
    st = state(uid)
    p = post(int(st[4:])) if st.startswith("pub:") and st[4:].isdigit() else None
    return p if p and p["status"] == "draft" and p["owner"] == uid else None


async def on_message(context, msg, uid):
    """True, якщо повідомлення власниці стосується постів. Довгу роботу (ШІ) робимо окремо, щоб покупці не чекали."""
    origin = msg.forward_origin
    src = getattr(origin, "chat", None) or getattr(origin, "sender_chat", None)
    draft, asking = draft_of(uid), state(uid).startswith("ask")
    if src and not draft and not asking:
        ok = await connect_by_id(context.bot, uid, src.id)
        if not ok:
            await say(context.bot, uid, T.PG_FWD_NOT_ADMIN.format(title=esc(src.title)))
        return True
    words = msg.text or msg.caption or ""
    voice = msg.voice or msg.audio
    mine = bool(PUB.match(words) or POLL.match(words))
    if not mine and (asking or not (draft or voice or msg.photo)):
        return False
    _busy[uid] = _busy.get(uid, 0) + 1
    context.application.create_task(_work(context.bot, msg, uid, seen(uid)))
    return True


async def _work(bot, msg, uid, pv):
    try:
        async with _locks.setdefault(uid, asyncio.Lock()):
            await _handle(bot, msg, uid, pv)
    finally:
        _busy[uid] -= 1


def seen(uid):
    """Прев'ю, яке власниця бачила останнім: [пост, правка, коли, повідомлення з кнопками]"""
    return json.loads(db.kv(f"pv:{uid}") or "null")


def plus(context, uid):
    """«+» публікує останнє прев'ю. Якщо в цю мить ще готується нове, кажемо зачекати."""
    pv, busy = seen(uid), _busy.get(uid)

    async def work():
        if busy:
            return await say(context.bot, uid, T.P_PLUS_EARLY)
        async with _locks.setdefault(uid, asyncio.Lock()):
            await _plus(context.bot, uid, pv)
    context.application.create_task(work())


async def _plus(bot, uid, pv):
    now = draft_of(uid)
    p = post(pv[0]) if pv else None
    if now and (not p or now["id"] != p["id"]):  # почато новий пост, прев'ю ще не було
        return await preview(bot, uid, now["id"])
    if not p or p["status"] != "draft" or p["owner"] != uid:
        return await say(bot, uid, T.P_PLUS_NOTHING)
    if not now or p["rev"] != pv[1] or time.time() - pv[2] > 3600:
        await say(bot, uid, T.P_PLUS_AGAIN)
        return await preview(bot, uid, p["id"])
    await approve(bot, uid, p, pv[3])


async def new_by_button(bot, uid):
    """«➕ Новий пост»: якщо підключено один канал, пост піде туди, інакше агент спитає."""
    rows = chats()
    if not rows:
        return await say(bot, uid, T.P_NO_CHATS)
    main = [r for r in rows if r["type"] == "channel"] or rows
    old = draft_of(uid)
    if old:
        move(old["id"], "draft", "replaced")
    db.kv(f"pub_photo:{uid}", "")
    await preview(bot, uid, new_post(uid, chat_id=main[0]["chat_id"] if len(main) == 1 else None))


async def new_with_text(bot, uid, text):
    """Готовий текст від Claude → прев'ю поста. Фото, надіслане за останню годину, додаємо одразу."""
    rows = chats()
    if not rows:
        return await say(bot, uid, T.P_NO_CHATS)
    async with _locks.setdefault(uid, asyncio.Lock()):
        main = [r for r in rows if r["type"] == "channel"] or rows
        old = draft_of(uid)
        photo = (old or {}).get("photo") or ""
        if old:
            move(old["id"], "draft", "replaced")
        saved = json.loads(db.kv(f"pub_photo:{uid}") or "[]")
        if saved and saved[1] > time.time() - 3600:
            photo = saved[0]
        db.kv(f"pub_photo:{uid}", "")
        await preview(bot, uid, new_post(uid, chat_id=main[0]["chat_id"] if len(main) == 1 else None, text=text, photo=photo))


async def _handle(bot, msg, uid, pv):
    draft = draft_of(uid)
    raw = msg.text_html if msg.text else (msg.caption_html if msg.caption else "")
    photo = msg.photo[-1].file_id if msg.photo else ""
    if msg.media_group_id and photo:  # альбом приходить окремими повідомленнями: беремо перше фото
        if db.kv(f"pub_album:{uid}") == msg.media_group_id:
            if db.kv(f"pub_album_said:{uid}") != msg.media_group_id:
                db.kv(f"pub_album_said:{uid}", msg.media_group_id)
                await say(bot, uid, T.P_ONE_PHOTO)
            if not raw:
                return
            photo = ""
        else:
            db.kv(f"pub_album:{uid}", msg.media_group_id)
    note = ""
    voice = msg.voice or msg.audio
    if voice:
        await say(bot, uid, T.P_WAIT)
        try:
            data = await (await voice.get_file()).download_as_bytearray()
            heard = await ai.transcribe(data, "audio/ogg" if msg.voice else (voice.mime_type or "audio/mpeg"))
        except ai.AIError as e:
            return await say(bot, uid, T.P_VOICE_FAIL.format(why=e))
        except TelegramError as e:
            return await say(bot, uid, T.P_VOICE_FAIL.format(why=esc(e)))
        if not heard:
            return await say(bot, uid, T.P_VOICE_FAIL.format(why=""))
        if PLUS.fullmatch(heard):
            return await _plus(bot, uid, pv)
        raw = esc(heard)
        if not draft and not PUB.match(heard) and not POLL.match(heard):
            if on_task:  # наговорене завдання («напиши пост про…») виконує Claude, див. do_task у bot.py
                await say(bot, uid, T.P_HEARD.format(text=esc(heard[:3000])))
                return await on_task(bot, uid, heard)
            return await say(bot, uid, T.P_HEARD_HINT.format(text=esc(heard[:3000])))
        await say(bot, uid, T.P_HEARD.format(text=esc(heard[:3000])))
    elif not raw and not photo:
        return await say(bot, uid, T.P_ONLY_PHOTO)

    if photo and not raw:
        if draft:
            change(draft["id"], photo=photo)
            return await preview(bot, uid, draft["id"])
        db.kv(f"pub_photo:{uid}", json.dumps([photo, int(time.time())]))
        return await say(bot, uid, T.P_PHOTO_SAVED)

    rows = chats()
    if not rows:
        return await say(bot, uid, T.P_NO_CHATS)
    now = datetime.now(config.TZ)
    if not voice:
        await say(bot, uid, T.P_WAIT)
    by_ai = True
    try:
        d = await ai.parse(raw, [r["title"] for r in rows], f"{now:%Y-%m-%d %H:%M}, {T.WEEKDAYS[now.weekday()]}",
                           {"група": (chat_row(draft["chat_id"]) or {}).get("title"), "text": draft["text"],
                            "poll": json.loads(draft["poll"]) if draft["poll"] else None,
                            "when": when_text(draft["at"])} if draft else None)
    except ai.AIError as e:
        by_ai = False
        d = simple_parse(raw, bool(draft), now)
        note = T.P_NO_AI.format(why=e)
    if not draft and d["action"] == "edit":
        d["action"] = "new"
    empty = draft and not (draft["text"] or draft["photo"] or draft["poll"])
    if empty and d["action"] == "none":  # чекали текст поста, отже це він і є
        d = {"action": "edit", "text": raw}
    elif empty and d["action"] == "new" and not d.get("group"):
        d["action"] = "edit"
    if d["action"] == "none":
        return await say(bot, uid, T.P_NOT_CLEAR if draft else T.P_HEARD_HINT.format(text=esc(plain(raw)[:3000])))

    f = {}
    if isinstance(d.get("text"), str):
        f["text"] = clean(d["text"])
        if by_ai and f["text"]:
            odd = odd_numbers(raw + " " + (draft["text"] if draft and d["action"] == "edit" else ""),
                              f["text"] + " " + json.dumps(d.get("poll") or "", ensure_ascii=False) + " " + str(d.get("when") or ""),
                              allow_missing=d["action"] == "edit")
            # час публікації, який ШІ записав окремо, не є зміною цифр
            odd = [n for n in odd if n not in numbers(str(d.get("when") or "").replace("-", " "))]
            note += T.P_NUMBERS.format(nums=esc(", ".join(odd))) if odd else ""
    if isinstance(d.get("poll"), dict):
        q = d["poll"]
        f["poll"] = json.dumps({"question": no_dash(str(q.get("question") or "")).strip(), "multiple": bool(q.get("multiple")),
                                "options": [no_dash(str(o)).strip() for o in q.get("options") or [] if str(o).strip()]},
                               ensure_ascii=False)
    elif d.get("remove_poll"):
        f["poll"] = ""
    if photo:
        f["photo"] = photo
    elif d.get("remove_photo"):
        f["photo"] = ""
    w = d.get("when")
    if w == "now":
        f["at"] = 0
    elif isinstance(w, int):
        f["at"] = w
    elif w:
        try:
            f["at"] = int(datetime.strptime(str(w)[:16].replace("T", " "), "%Y-%m-%d %H:%M").replace(tzinfo=config.TZ).timestamp())
        except ValueError:
            return await say(bot, uid, T.P_NOT_CLEAR)
    found = match_group(d.get("group"), rows)
    if d["action"] == "edit":
        if d.get("group"):
            f["chat_id"] = found[0]["chat_id"] if len(found) == 1 else None
        if not f:
            return await say(bot, uid, T.P_NOT_CLEAR)
        if not change(draft["id"], **f):
            return await say(bot, uid, T.P_DONE_ALREADY)
        pid = draft["id"]
    else:
        if draft:
            move(draft["id"], "draft", "replaced")
        saved = json.loads(db.kv(f"pub_photo:{uid}") or "[]")
        if "photo" not in f and saved and saved[1] > time.time() - 3600:
            f["photo"] = saved[0]
        db.kv(f"pub_photo:{uid}", "")
        pid = new_post(uid, chat_id=found[0]["chat_id"] if len(found) == 1 else None, **f)
    await preview(bot, uid, pid, note)


# ================== кнопки ==================

async def on_callback(context, q, uid, data):
    bot = context.bot
    parts = data.split(":")
    act = parts[1]
    if act == "groups":
        return await show_groups(bot, uid)
    if act == "plan":
        return await show_plan(bot, uid)
    if act == "new":
        return await new_by_button(bot, uid)
    if act == "conn":
        if not await connect_by_id(bot, uid, int(parts[2])):
            await say(bot, uid, T.RIGHT_ADMIN[0].upper() + T.RIGHT_ADMIN[1:])
        return
    p = post(int(parts[2]))
    if not p or p["owner"] != uid:
        return await say(bot, uid, T.P_DONE_ALREADY)
    pid = p["id"]
    if act == "open":  # запланований пост: знімаємо з розкладу і показуємо
        if not move(pid, "scheduled", "draft"):
            return await say(bot, uid, T.P_DONE_ALREADY)
        await say(bot, uid, T.PLAN_OPENED)
        return await preview(bot, uid, pid)
    if p["status"] != "draft":
        return await say(bot, uid, T.P_DONE_ALREADY)
    if act == "to":
        if chat_row(int(parts[3])) and change(pid, chat_id=int(parts[3])):
            await preview(bot, uid, pid)
        return
    rev = int(parts[3])
    if act == "no":
        move(pid, "draft", "cancelled")
        if state(uid) == f"pub:{pid}":
            state(uid, "")
        await _no_buttons(bot, uid, q.message.message_id)
        return await say(bot, uid, T.P_CANCELLED)
    if rev != p["rev"]:
        return await say(bot, uid, T.P_OLD)
    if act == "edit":
        state(uid, f"pub:{pid}")
        return await say(bot, uid, T.P_EDIT_ASK)
    if act == "ok":
        await approve(bot, uid, p, q.message.message_id)


async def approve(bot, uid, p, mid):
    """Власниця підтвердила саме це прев'ю кнопкою або плюсиком."""
    pid = p["id"]
    if not ready(p):
        return await say(bot, uid, T.P_CANT)
    later = p["at"] > time.time()
    if later:
        need = await _need(bot, p["chat_id"])
        if need:
            return await say(bot, uid, T.PG_NEED.format(title=title_of(p["chat_id"]), need=need) + "\n\n" + T.P_FAIL)
    if not move(pid, "draft", "scheduled" if later else "sending", p["rev"]):
        return await say(bot, uid, T.P_DONE_ALREADY)
    if state(uid) == f"pub:{pid}":
        state(uid, "")
    await _no_buttons(bot, uid, mid)
    if later:
        return await say(bot, uid, T.P_SCHEDULED.format(when=when_text(p["at"]), title=title_of(p["chat_id"])))
    await publish(bot, p)


async def _no_buttons(bot, uid, mid):
    try:
        await bot.edit_message_reply_markup(chat_id=uid, message_id=mid)
    except TelegramError:
        pass


async def plan_cmd(update, context):
    if update.effective_user and config.is_admin(update.effective_user.id):
        await show_plan(context.bot, update.effective_user.id)


async def show_plan(bot, uid):
    items = [p for p in scheduled() if p["owner"] == uid][:20]
    if not items:
        return await say(bot, uid, T.PLAN_EMPTY)
    rows, btns = [], []
    for i, p in enumerate(items, 1):
        words = plain(p["text"]) or (json.loads(p["poll"])["question"] if p["poll"] else "фото")
        rows.append(f"{i}. <b>{when_text(p['at'])}</b>, «{title_of(p['chat_id'])}»\n{esc(words[:80])}")
        btns.append((str(i), f"pb:open:{p['id']}"))
    await say(bot, uid, T.PLAN_TITLE.format(rows="\n\n".join(rows)), kb([btns[i:i + 5] for i in range(0, len(btns), 5)]))


# ================== публікація ==================

async def _need(bot, cid):
    try:
        chat = await bot.get_chat(cid)
        need = await check(bot, chat)
        if chat_row(cid):
            save_chat(chat, need)
        return need
    except ChatMigrated as e:
        migrate(cid, e.new_chat_id)
        return await _need(bot, e.new_chat_id)
    except (Forbidden, BadRequest):
        return T.RIGHT_ADMIN


def why(e):
    s = str(e)
    if "topic" in s.lower() and "closed" in s.lower():
        return T.RIGHT_TOPICS
    if isinstance(e, Forbidden):
        return T.RIGHT_ADMIN
    return T.RIGHT_UNKNOWN.format(err=esc(s))


def link(m):
    """Посилання на пост і пояснення, якщо воно не для всіх."""
    if not m.link:
        return T.P_NO_LINK
    return m.link + ("" if m.chat.username else T.P_LINK_PRIVATE)


async def publish(bot, p):
    """Пост уже в стані sending: ніхто інший його не надішле."""
    uid, pid, first, sent = p["owner"], p["id"], None, False
    try:
        need = await _need(bot, p["chat_id"])
        p["chat_id"] = post(pid)["chat_id"]  # міг змінитися, якщо група стала великою
        title = title_of(p["chat_id"])
        if need:
            return await _back(bot, p, T.PG_NEED.format(title=title, need=need))
    except TelegramError as e:  # до надсилання ще не дійшло, тому можна спокійно повернути
        return await _back(bot, p, esc(e))
    # Фото, довгий текст і опитування це окремі повідомлення. Якщо щось уже вийшло, вдруге не надсилаємо.
    try:
        first = await _send(lambda: deliver_first(bot, p["chat_id"], p))
        sent = first is not None
        if has_tail(p):
            await _send(lambda: bot.send_message(p["chat_id"], p["text"], parse_mode=HTML))
    except (BadRequest, Forbidden, RetryAfter) as e:
        if not sent:
            return await _back(bot, p, T.PG_NEED.format(title=title, need=why(e)))
        move(pid, "sending", "unsure")
        return await say(bot, uid, T.P_UNSURE.format(title=title))
    except TelegramError as e:
        log.warning("publish %s: %s", pid, e)
        move(pid, "sending", "unsure")
        return await say(bot, uid, T.P_UNSURE.format(title=title))
    trouble = ""
    if p["poll"]:
        q = json.loads(p["poll"])
        try:
            m = await _send(lambda: bot.send_poll(p["chat_id"], q["question"], q["options"], is_anonymous=True,
                                                  allows_multiple_answers=bool(q.get("multiple"))))
            first = first or m
        except TelegramError as e:
            unsure = isinstance(e, NetworkError) and not isinstance(e, BadRequest)
            if not first and not unsure:
                return await _back(bot, p, T.PG_NEED.format(title=title, need=why(e)))
            if not first:
                move(pid, "sending", "unsure")
                return await say(bot, uid, T.P_UNSURE.format(title=title))
            trouble = "\n\n" + T.P_POLL_FAIL.format(err=esc(e))
    move(pid, "sending", "sent")
    with db.conn() as c:
        c.execute("UPDATE posts SET sent_at=? WHERE id=?", (int(time.time()), pid))
    await say(bot, uid, T.P_SENT.format(title=title, link=link(first)) + trouble)


async def _send(call):
    """Якщо Telegram просить трохи зачекати, чекаємо і пробуємо ще раз (пост при цьому не вийшов)."""
    try:
        return await call()
    except RetryAfter as e:
        if e.retry_after > 30:
            raise
        await asyncio.sleep(e.retry_after + 1)
        return await call()


async def _back(bot, p, text):
    """Нічого не вийшло: повертаємо в чернетки, щоб знову потрібне було «✅»."""
    move(p["id"], "sending", "draft")
    change(p["id"], at=0 if p["at"] and p["at"] <= time.time() else p["at"])
    await say(bot, p["owner"], f"{T.P_FAIL}\n\n{text}\n\n{T.P_FAIL_BACK}")
    await preview(bot, p["owner"], p["id"])


async def job(context):
    """Щопівхвилини: чи не час заплановані пости."""
    now = time.time()
    for p in scheduled():
        if p["at"] > now:
            break
        try:
            if p["at"] < now - LATE:
                if move(p["id"], "scheduled", "draft"):
                    change(p["id"])
                    await say(context.bot, p["owner"], T.P_MISSED.format(title=title_of(p["chat_id"]), when=when_text(p["at"])))
                    await preview(context.bot, p["owner"], p["id"])
            elif move(p["id"], "scheduled", "sending"):
                await publish(context.bot, p)
        except Exception as e:  # один невдалий пост не зупиняє інші
            log.exception("scheduled %s: %s", p["id"], e)


async def remind_job(context):
    """Щонеділі ввечері: підготувати пости на тиждень. Один раз; якщо не дійшло, ще раз за 10 хвилин до 23:00."""
    now = datetime.now(config.TZ)
    if now.weekday() != 6 or not T.REMIND_HOUR <= now.hour < 23 or not config.ADMIN_IDS:
        return
    day = f"{now:%Y-%m-%d}"
    if db.kv("remind_day") == day:
        return
    monday = (now - timedelta(days=6)).replace(hour=0, minute=0, second=0, microsecond=0)
    a, b, c_ = [int((monday + timedelta(days=n)).timestamp()) for n in (0, 7, 14)]
    with db.conn() as c:
        done = c.execute("SELECT COUNT(*) FROM posts WHERE status='sent' AND COALESCE(sent_at, created)>=?", (a,)).fetchone()[0]
        plan = c.execute("SELECT COUNT(*) FROM posts WHERE status='scheduled' AND at>=? AND at<?", (b, c_)).fetchone()[0]
    db.kv("remind_day", day)  # ДО відправки: після перезапуску другого нагадування не буде
    if not await tell_owners(context.bot, T.REMIND.format(done=done, plan=plan), kb([[(T.BTN_NEW_POST, "pb:new")]])):
        db.kv("remind_day", "")


async def after_restart(bot):
    """Якщо перезапуск стався посеред публікації, не ризикуємо надіслати вдруге."""
    with db.conn() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM posts WHERE status='sending'").fetchall()]
        c.execute("UPDATE posts SET status='unsure' WHERE status='sending'")
    for p in rows:
        try:
            await say(bot, p["owner"], T.P_UNSURE.format(title=title_of(p["chat_id"])))
        except TelegramError as e:
            log.warning("restart: %s", e)


def add_handlers(app):
    app.add_handler(ChatMemberHandler(on_my_member, ChatMemberHandler.MY_CHAT_MEMBER))
    app.add_handler(MessageHandler(filters.StatusUpdate.MIGRATE, on_migrate))
    app.job_queue.run_repeating(job, interval=30, first=15)
    app.job_queue.run_repeating(remind_job, interval=600, first=90)
