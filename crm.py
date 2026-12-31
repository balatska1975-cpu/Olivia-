"""Клієнти: картки людей із замовленнями, статусами й нотатками. Бачить лише власниця («Керування» → «👥 Клієнти»).
Картка з'являється сама з замовлення в агенті чи в Direct, або її додає власниця. Телефон і адресу сюди НЕ записуємо:
вони лишаються в повідомленні із замовленням. Збій тут не має зачепити саме замовлення: order() і asked() помилок не кидають."""
import json
import logging
import re
import time
from datetime import datetime

from telegram.error import BadRequest

import brain
import commands
import config
import db
import posts
import texts as T

log = logging.getLogger("agent.crm")
esc, say, kb = posts.esc, posts.say, posts.kb
PAGE = 8           # карток на сторінці списку
WAIT = 900         # скільки секунд чекаємо текст (нотатку, місто, ім'я)
FIELDS = ("name", "nick", "src", "items", "city", "status", "note", "hist", "seen", "ordered", "updated")
OPEN = ("ask", "new", "unk")  # замовлення ще не відправлене: нове повідомлення доповнює його


# ================== база ==================

def setup(path=None):
    with db.conn(path) as c:
        c.execute("""CREATE TABLE IF NOT EXISTS clients (id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT UNIQUE, name TEXT DEFAULT '',
            nick TEXT DEFAULT '', src TEXT DEFAULT '', items TEXT DEFAULT '[]', city TEXT DEFAULT '', status TEXT DEFAULT 'ask',
            note TEXT DEFAULT '', hist TEXT DEFAULT '[]', seen INTEGER DEFAULT 1, ordered INTEGER DEFAULT 0,
            created INTEGER, updated INTEGER)""")


def _row(r):
    return {**dict(r), "items": json.loads(r["items"]), "hist": json.loads(r["hist"])} if r else None


def get(cid):
    with db.conn() as c:
        return _row(c.execute("SELECT * FROM clients WHERE id=?", (cid,)).fetchone())


def by_key(key):
    with db.conn() as c:
        return _row(c.execute("SELECT * FROM clients WHERE key=?", (key,)).fetchone())


def add(key, name, nick="", src="", status="ask"):
    now = int(time.time())
    with db.conn() as c:
        c.execute("INSERT OR IGNORE INTO clients (key, name, nick, src, status, created, updated) VALUES (?,?,?,?,?,?,?)",
                  (key, (name or "")[:80], (nick or "").lstrip("@")[:64], src, status, now, now))
    return by_key(key)


def add_old(key, name, nick, src, items, city, status, at):
    """Картка зі старої розмови. Дати ставимо тодішні, наявну картку не чіпаємо."""
    with db.conn() as c:
        c.execute("INSERT OR IGNORE INTO clients (key, name, nick, src, items, city, status, seen, ordered, created, updated) VALUES (?,?,?,?,?,?,?,1,?,?,?)",
                  (key, name, nick, src, json.dumps(items, ensure_ascii=False), city, status, int(at) if status == "old" else 0, int(at), int(at)))


def put(cid, **k):
    k["updated"] = int(time.time())
    assert set(k) <= set(FIELDS)
    vals = [json.dumps(v, ensure_ascii=False) if isinstance(v, list) else v for v in k.values()]
    with db.conn() as c:
        c.execute(f"UPDATE clients SET {', '.join(x + '=?' for x in k)} WHERE id=?", (*vals, cid))


def delete(cid):
    with db.conn() as c:
        c.execute("DELETE FROM clients WHERE id=?", (cid,))


LISTS = {"new": "seen=0", "wait": "status='new'", "sent": "status='sent'", "ask": "status='ask'", "old": "status='old'", "unk": "status='unk'", "all": "1=1"}
MAIN = ("ask", "new", "sent", "got", "lost")  # статуси, які можна поставити кнопкою


def rows(kind):
    with db.conn() as c:
        return [_row(r) for r in c.execute(f"SELECT * FROM clients WHERE {LISTS[kind]} ORDER BY updated DESC, id DESC").fetchall()]


def count(kind):
    with db.conn() as c:
        return c.execute(f"SELECT COUNT(*) FROM clients WHERE {LISTS[kind]}").fetchone()[0]


def merge(live, c):
    """Відновлення з копії: з двох карток однієї людини лишається новіша, картки, яких у копії немає, додаються."""
    try:
        cards = live.execute("SELECT * FROM clients").fetchall()
    except Exception:  # поточна база старіша за цю версію
        return
    for r in cards:
        r = dict(r)
        old = c.execute("SELECT updated FROM clients WHERE key=?", (r["key"],)).fetchone()
        if old and old[0] >= r["updated"]:
            continue
        c.execute("DELETE FROM clients WHERE key=?", (r["key"],))
        if c.execute("SELECT 1 FROM clients WHERE id=?", (r["id"],)).fetchone():
            r.pop("id")
        c.execute(f"INSERT INTO clients ({', '.join(r)}) VALUES ({','.join('?' * len(r))})", tuple(r.values()))


# ================== що людина написала ==================

SIZE = re.compile(r"(?<!\w)(2XL|3XL|XXL|XL|[SML])(?!\w)")
BUYS = re.compile(r"(?<!\w)(?:беру|берем\w*|візьму|куплю|замовл\w+|замовити)(?!\w)", re.I)


def size_of(text):
    """Розмір, якщо він у тексті один. «м. Львів» і «с. Рудно» за розмір не беремо."""
    t = re.sub(r"(?<!\w)[мсMC]\.\s*(?=[А-ЯІЇЄҐ])", " ", text or "")
    found = {("2XL" if x == "XXL" else x) for x in SIZE.findall(t.upper().translate(str.maketrans("МХЛС", "MXLS")))}
    return found.pop() if len(found) == 1 else ""


def model_of(text):
    """Модель за словами людини. Лише коли підходить одна, інакше порожньо: краще спитати, ніж вигадати."""
    words, best = re.findall(r"\w+", (text or "").lower()), {}
    for key, (name, _) in T.PRODUCTS.items():
        stems = {w[:max(3, len(w) - 2)] for w in re.findall(r"\w{4,}", name.lower()) if w not in ("принт", "стилі")}
        best[key] = sum(any(x.startswith(s) for x in words) for s in stems)
    top = max(best.values(), default=0)
    hit = [k for k, n in best.items() if n == top]
    return hit[0] if top and len(hit) == 1 else ""


def city_of(text):
    """Місто зі списку T.CITIES, якщо воно в тексті одне. Вулиці й прізвища не вгадуємо."""
    found = [city for city, words in T.CITIES.items() if re.search(rf"(?<!\w)(?:{words})(?!\w)", text or "", re.I)]
    return found[0] if len(found) == 1 else ""


# ================== записи з розмов ==================

def _name(key):
    return T.PRODUCTS[key][0] if key in T.PRODUCTS else T.SOLD.get(key, key)


def _join(old, new):
    """Та сама модель з іншим розміром замінюється, інша додається."""
    out = [list(x) for x in old]
    for name, size in new:
        same = next((x for x in out if x[0] == name), None)
        if same:
            same[1] = size or same[1]
        else:
            out.append([name, size])
    return out[-10:]


def _save(key, name, nick, src, picks, text, status):
    r = by_key(key) or add(key, name, nick, src)
    if not picks and model_of(text):
        picks = {model_of(text): ""}
    items = [[_name(k), s or (size_of(text) if len(picks) == 1 else "")] for k, s in picks.items()]
    city = city_of(text) or r["city"]
    who = {"name": (name or r["name"])[:80], "nick": (nick or r["nick"]).lstrip("@")[:64]}
    if status == "ask":  # просто питання: чинне замовлення не чіпаємо
        put(r["id"], **who, **({"items": _join([], items) or r["items"], "city": city} if r["status"] == "ask" else {}))
        return
    now = int(time.time())
    if r["status"] in OPEN:
        items = _join(r["items"] if r["status"] == "new" else [], items) or r["items"]
        put(r["id"], **who, items=items, city=city, status="new", seen=0, ordered=now)
    else:  # попереднє вже відправлене чи завершене: це нове замовлення, старе йде в історію
        put(r["id"], **who, items=items, city=city, status="new", seen=0, ordered=now, hist=_past(r))


def _past(r):
    return (r["hist"] + [[r["ordered"] or r["updated"], things(r["items"]), r["status"]]])[-20:]


def order(key, name, nick, src, picks, text):
    try:
        _save(key, name, nick, src, picks, text, "new")
    except Exception:
        log.exception("crm order")


def asked(key, name, nick, src, picks, text):
    try:
        _save(key, name, nick, src, picks, text, "ask")
    except Exception:
        log.exception("crm asked")


def tg_src(uid):
    src = (db.user(uid) or {}).get("src")
    return T.CL_FROM_TG + (f", {commands.src_name(src)}" if src else "")


# ================== вигляд ==================

def things(items):
    return "; ".join(name + (f", {T.CL_SIZE} {size}" if size else "") for name, size in items)


def day(at):
    return f"{datetime.fromtimestamp(at, config.TZ):%d.%m.%Y}" if at else ""


def person(r):
    name = esc(r["name"] or T.CL_NOBODY)
    if not r["nick"]:
        return f"<b>{name}</b>"
    url = "https://www.instagram.com/" if r["key"].startswith("d:") else "https://t.me/"
    return f"<b>{name}</b> · <a href=\"{url}{esc(r['nick'])}\">@{esc(r['nick'])}</a>"


def card(r):
    out = [f"👤 {person(r)}", esc(r["src"]), "", f"🛍 {esc(things(r['items'])) or T.CL_NO_ITEMS}", f"📍 {esc(r['city']) or T.CL_NO_CITY}",
           f"{T.CL_STATUS_IS} <b>{T.CL_STATUS[r['status']]}</b>" + (f" · {day(r['ordered'] or r['updated'])}" if r["ordered"] or r["status"] in ("ask", "unk") else "")]
    if r["note"]:
        out.append(f"📝 {esc(r['note'])}")
    if r["hist"]:
        out += ["", f"<b>{T.CL_HIST}</b>"] + [f"• {day(at)}: {esc(what) or T.CL_NO_ITEMS} ({T.CL_STATUS[s].lower()})" for at, what, s in r["hist"][-5:]]
    i = r["id"]
    marks = [((T.CL_NOW if s == r["status"] else "") + name, f"cl:s:{i}:{s}") for s, name in T.CL_STATUS.items() if s in MAIN]
    return "\n".join(out), kb([marks[:2], marks[2:4], marks[4:],
                               [(T.BTN_CL_ITEM, f"cl:e:{i}:r"), (T.BTN_CL_MORE, f"cl:e:{i}:a")],
                               [(T.BTN_CL_CITY, f"cl:y:{i}"), (T.BTN_CL_NOTE, f"cl:n:{i}")],
                               ([(T.BTN_CL_WRITE, f"cl:w:{i}")] if target_of(r) else []) + [(T.BTN_CL_DEL, f"cl:d:{i}")],
                               [(T.BTN_CL_BACK, "cl:menu")]])


def menu():
    n = {k: count(k) for k in LISTS}
    rows_ = [[(T.CL_LISTS[k].format(n=n[k]), f"cl:l:{k}:0")] for k in ("new", "wait")]
    rows_ += [[(T.CL_LISTS[k].format(n=n[k]), f"cl:l:{k}:0") for k in ("sent", "ask")], [(T.CL_LISTS["all"].format(n=n["all"]), "cl:l:all:0"), (T.BTN_CL_FIND, "cl:find")]]
    rows_[3:3] = [[(T.CL_LISTS[k].format(n=n[k]), f"cl:l:{k}:0")] for k in ("old", "unk") if n[k]]
    rows_ += [[(T.BTN_CL_ADD, "cl:add")], [(T.BTN_OC, "clh:count")], [(T.BTN_CL_ADMIN, "adm")]]
    return T.CL_MENU if n["all"] else T.CL_MENU_EMPTY, kb(rows_)


def list_view(title, found, page, kind):
    last = max(0, (len(found) - 1) // PAGE)
    page = min(max(page, 0), last)
    buttons = [[(" · ".join(x for x in ((r["name"] or T.CL_NOBODY)[:24], (r["items"][0][0][:24] if r["items"] else ""), r["items"][0][1] if r["items"] else "") if x), f"cl:c:{r['id']}")]
               for r in found[page * PAGE:(page + 1) * PAGE]]
    nav = ([(T.CAR_PREV, f"cl:l:{kind}:{page - 1}")] if page else []) + ([(T.CAR_NEXT, f"cl:l:{kind}:{page + 1}")] if page < last else [])
    return f"<b>{title}</b>" + ("" if found else "\n\n" + T.CL_LIST_EMPTY), kb(buttons + ([nav] if nav and kind else []) + [[(T.BTN_CL_BACK, "cl:menu")]])


async def show(bot, uid, view, msg=None):
    text, markup = view
    if msg:
        try:
            await bot.edit_message_text(text, chat_id=uid, message_id=msg, parse_mode=posts.HTML, reply_markup=markup, disable_web_page_preview=True)
            return
        except BadRequest as e:
            if "not modified" in str(e).lower():
                return
    await say(bot, uid, text, markup)


async def open_card(bot, uid, cid, msg=None):
    r = get(cid)
    if not r:
        return await show(bot, uid, (T.CL_GONE, kb([[(T.BTN_CL_BACK, "cl:menu")]])), msg)
    if not r["seen"]:
        with db.conn() as c:  # без updated: перегляд не змінює порядок у списку
            c.execute("UPDATE clients SET seen=1 WHERE id=?", (cid,))
    await show(bot, uid, card(r), msg)


def target_of(r):
    """Куди піде відповідь: у тому ж вигляді, що й під питаннями (q:...). Додані вручну: нікуди."""
    kind, _, ident = r["key"].partition(":")
    return ident if kind == "t" else f"d|{ident}|{r['name'] or T.CL_NOBODY}" if kind == "d" else ""


# ================== кнопки ==================

def wait(uid, what):
    db.kv(f"st:{uid}", f"cl:{int(time.time())}:{what}")


async def on_callback(bot, uid, data, mid):
    """Повертає ключ для «Написати» (далі працює звичайна відповідь у bot.py) або None."""
    p = data.split(":")
    act = p[1]
    if act == "q":  # «Картка клієнта» під питанням чи замовленням
        target = str(db.kv(f"q:{mid}") or "")
        if target.startswith("d|"):
            _, conv, name = target.split("|", 2)
            key, info = f"d:{conv}", (name, db.kv(f"dm_nick:{conv}") or "", T.CL_FROM_AD if db.kv(f"dm_ad:{conv}") else T.CL_FROM_DM)
        elif target.isdigit():
            u = db.user(int(target)) or {}
            key, info = f"t:{target}", (u.get("name"), u.get("username"), tg_src(int(target)))
        else:
            return await say(bot, uid, T.CL_GONE)
        return await open_card(bot, uid, (by_key(key) or add(key, *info))["id"])
    if act == "menu":
        return await show(bot, uid, menu(), mid)
    if act == "l" and p[2] in LISTS:
        return await show(bot, uid, list_view(T.CL_TITLES[p[2]], rows(p[2]), int(p[3]), p[2]), mid)
    if act in ("find", "add"):
        wait(uid, act)
        return await say(bot, uid, T.CL_ASK[act], kb([[(T.BTN_CANCEL, "cl:menu")]]))
    r = get(int(p[2])) if len(p) > 2 and p[2].isdigit() else None
    if not r:
        return await open_card(bot, uid, 0, mid)
    cid, back = r["id"], [(T.BTN_BACK, f"cl:c:{r['id']}")]
    if act == "s" and p[3] in MAIN:
        if p[3] != r["status"]:
            k = {"status": p[3], "seen": 1}
            if p[3] == "new" and not r["ordered"]:
                k["ordered"] = int(time.time())
            put(cid, **k)
        return await open_card(bot, uid, cid, mid)
    if act in ("n", "y"):
        wait(uid, f"{act}:{cid}")
        return await say(bot, uid, T.CL_ASK[act].format(name=esc(r["name"])), kb([back]))
    if act == "e":  # яка модель: r замінює, a додає ще одну
        names = [(T.PRODUCTS[k][0], f"cl:m:{cid}:{p[3]}:{k}") for k in T.PRODUCTS]
        return await show(bot, uid, (T.CL_PICK_MODEL, kb([[x] for x in names] + [[(T.BTN_CL_OTHER, f"cl:o:{cid}:{p[3]}")], back])), mid)
    if act == "o":
        wait(uid, f"o{p[3]}:{cid}")
        return await say(bot, uid, T.CL_ASK["o"], kb([back]))
    if act == "m":
        sizes = [(s, f"cl:z:{cid}:{p[3]}:{p[4]}:{s}") for s in ("S", "M", "L", "XL", "2XL")]
        return await show(bot, uid, (T.CL_PICK_SIZE.format(name=esc(_name(p[4]))), kb([sizes[:3], sizes[3:], [(T.BTN_CL_NO_SIZE, f"cl:z:{cid}:{p[3]}:{p[4]}:-")], back])), mid)
    if act == "z":
        item = [[_name(p[4]), "" if p[5] == "-" else p[5]]]
        put(cid, items=(r["items"] + item)[-10:] if p[3] == "a" else item)
        return await open_card(bot, uid, cid, mid)
    if act == "d":
        return await show(bot, uid, (T.CL_DEL_ASK.format(name=esc(r["name"] or T.CL_NOBODY)), kb([[(T.BTN_CL_DEL_YES, f"cl:x:{cid}")], back])), mid)
    if act == "x":
        delete(cid)
        return await show(bot, uid, (T.CL_DELETED, kb([[(T.BTN_CL_BACK, "cl:menu")]])), mid)
    if act == "w" and target_of(r):
        db.kv(f"q:c{cid}", target_of(r))
        return f"c{cid}"
    await open_card(bot, uid, cid, mid)


async def on_text(bot, uid, text):
    """Власниця пише нотатку, місто, ім'я чи пошук. False: це не для карток (минув час або це пост чи завдання)."""
    st = db.kv(f"st:{uid}") or ""
    if not st.startswith("cl:"):
        return False
    db.kv(f"st:{uid}", "")
    _, at, what = st.split(":", 2)
    text = text.strip()
    if not text or time.time() - int(at) > WAIT or posts.PLUS.fullmatch(text) or posts.PUB.match(text) or brain.TASK.match(text):
        return False
    if what == "find":
        q = text.lower().lstrip("@")
        found = [r for r in rows("all") if q in " ".join((r["name"], r["nick"], r["city"], r["note"], things(r["items"]))).lower()]
        await show(bot, uid, list_view(T.CL_FOUND.format(q=esc(text[:40]), n=len(found)), found[:PAGE * 3], 0, "") if len(found) <= PAGE else
                   (f"<b>{T.CL_FOUND.format(q=esc(text[:40]), n=len(found))}</b>", kb([[(" · ".join(x for x in ((r["name"] or T.CL_NOBODY)[:24], r["items"][0][0][:24] if r["items"] else "") if x), f"cl:c:{r['id']}")] for r in found[:30]] + [[(T.BTN_CL_BACK, "cl:menu")]])))
        return True
    if what == "add":
        r = add(f"m:{time.time_ns()}", text.split("\n")[0], src=T.CL_FROM_HAND, status="new")
        put(r["id"], ordered=int(time.time()))
        await open_card(bot, uid, r["id"])
        return True
    act, cid = what.split(":")
    r = get(int(cid))
    if r and act == "n":
        put(r["id"], note="" if text == "-" else text[:500])
    elif r and act == "y":
        put(r["id"], city="" if text == "-" else text[:80])
    elif r:
        item = [[text[:80], ""]]
        put(r["id"], items=(r["items"] + item)[-10:] if act == "oa" else item)
    await open_card(bot, uid, int(cid))
    return True
