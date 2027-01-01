"""Відповіді в Direct Instagram через Zernio (API v2). Думає Claude (brain.py), ключ той самий: ZERNIO_API_KEY.
Агент сам питає Zernio, що нового, кожні EVERY секунд: окрема адреса для вхідних повідомлень не потрібна.
Правила: відповідаємо самі лише новим людям. Розмова була раніше або власниця хоч раз написала сама: мовчимо без обмеження в часі,
питаємо її кнопками (shut), дозвіл діє на одну розмову, поки вона туди не напише (may);
замовлення, файли, телефони й невідоме йдуть власниці з кнопкою ➕, її відповідь повертається людині в Direct.
Instagram дозволяє агентові писати 24 години після останнього повідомлення людини, власниці особисто 7 днів."""
import asyncio
import hashlib
import json
import logging
import os
import re
import time
from datetime import datetime, timezone
from urllib.parse import quote

import httpx
from telegram.error import BadRequest, TelegramError

import brain
import config
import crm
import db
import instagram
import posts
import texts as T

log = logging.getLogger("agent.direct")
esc = posts.esc
API = "https://api.zernio.com/v2"
EVERY = 15            # секунд між перевірками: Zernio дозволяє 60 запитів на хвилину на все разом
MAX = 1000            # знаків в одному повідомленні Instagram
LATE = 12 * 3600      # давніше повідомлення (агент не працював) сам не відповідає, передає власниці
AUTO = 8              # відповідь за стільки секунд після людини це автовідповідь Instagram, а не власниця
TRIES = 8
DAY = 86400
WHO = {"d_user": "user", "d_agent": "agent", "d_owner": "owner"}
PHOTO = re.compile(r"(?<!\w)(?:фото\w*|фотк\w*|світлин\w*)(?!\w)", re.I)
LAUGH, SAD = re.compile("[😂🤣😮😯😲😆😄😁😹]"), re.compile("[😢😭😡🤬👎🤮😠💔]")
ANGRY = re.compile("[😡🤬👎🤮😠]")  # на таке ❤ не ставимо
PAST = 14 * DAY       # стільки попередньої розмови бачить Claude
PAIR = 45             # надіслала відео чи фото без слів: стільки секунд чекаємо на її питання, щоб прочитати разом
READ = 30             # скільки останніх повідомлень розмови читаємо
_tries, _wait, _locks = {}, [0.0], {}


class DMError(Exception):
    """Текст уже зрозумілий власниці. hard=True: саме не мине, треба щось зробити."""

    def __init__(self, text, hard=False):
        super().__init__(text)
        self.hard, self.code = hard, 0


# ================== Zernio ==================

def _why(code, d):
    e = d.get("error") if isinstance(d.get("error"), dict) else d
    name, text = str(e.get("code") or ""), instagram._safe(e.get("message") or d.get("error"))
    log.warning("direct: %s %s %s", code, name, text[:200])
    if code == 401:
        return DMError(T.IG_BAD_KEY, True)
    if code == 402:
        return DMError(T.IG_WHY_PLAN, True)
    if code == 412 or name in ("account_read_only", "account_scope_missing"):
        return DMError(T.DM_WHY_ACCOUNT, True)
    if code == 403:
        return DMError(T.DM_WHY_ACCESS, True)
    if code == 429:
        return DMError(T.IG_WHY_BUSY)
    if code >= 500:
        return DMError(T.IG_WHY_ZERNIO)
    if re.search(r"window|24.?hour|outside", f"{name} {text}", re.I):
        return DMError(T.DM_WHY_WINDOW)
    return DMError(T.IG_WHY_OTHER.format(err=esc(text[:150])) if text else T.IG_WHY_UNKNOWN)


async def call(method, path, body=None, params=None, key=""):
    """Відповідь Zernio або DMError. Повтор із тим самим key другого повідомлення не надсилає."""
    try:
        code, d = await instagram.call(method, path, body, params, key, timeout=30, base=API)
    except instagram.IGError as e:
        raise DMError(str(e), True)
    except httpx.HTTPError as e:
        log.warning("direct %s: %s", path.split("/")[1], type(e).__name__)
        raise DMError(T.IG_WHY_ZERNIO)
    if code >= 400:
        if code == 429:
            _wait[0] = time.time() + 60
        e = _why(code, d)
        e.code = code
        raise e
    return d


async def account_id():
    try:
        a = await instagram.account()
    except instagram.IGError as e:
        raise DMError(str(e), True)
    return str(a.get("_id") or a.get("id") or "")


async def access():
    """Чи пускає ключ до повідомлень. Запам'ятовує акаунт."""
    acc = await account_id()
    await call("GET", "/conversations", params={"accountId": acc, "limit": 1})
    db.kv("dm_acc", acc)


async def check():
    """Рядок у «Агента оновлено»."""
    if not config.ZERNIO_API_KEY:
        return ""
    try:
        await access()
        return T.DM_CHECK_OK
    except DMError as e:
        return T.DM_CHECK_BAD.format(why=e)


async def read(conv, limit=READ):
    """Останні повідомлення розмови, від старіших до новіших."""
    d = await call("GET", f"/conversations/{conv}/messages", params={"accountId": db.kv("dm_acc"), "sort": "sent-desc", "limit": limit})
    out = [m for m in d.get("data") or [] if m.get("id") and not m.get("isDeleted")]
    return sorted(reversed(out), key=at)  # в одну секунду: порядок Zernio


async def send(conv, text, key, human=False, photo=""):
    body = {"conversationId": conv, **({"attachmentUrl": photo, "attachmentType": "image"} if photo else {"message": text})}
    if human:  # лише для відповіді, яку власниця написала сама
        body.update(messagingType="MESSAGE_TAG", messageTag="HUMAN_AGENT")
    for i in range(2):
        try:
            d = await call("POST", "/messages", body, key=key)
            break
        except DMError as e:
            if i or e.hard or str(e) != T.IG_WHY_ZERNIO:
                raise
            await asyncio.sleep(2)
    return [str(x) for x in d.get("messageIds") or [d.get("messageId")] if x]


async def like(conv, mid):
    """❤ під повідомленням людини. Не вийшло: не біда, розмова й так завершена."""
    try:
        await call("POST", f"/conversations/{conv}/messages/{quote(mid, safe='')}/reactions", {"emoji": "❤️"}, {"accountId": db.kv("dm_acc")},
                   "dm-like-" + hashlib.sha1(mid.encode()).hexdigest())
        return True
    except DMError:
        return False


# ================== стан розмови ==================

def at(m):
    return instagram._ts(m.get("sentAt") or m.get("createdAt"))


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def uid_of(conv):
    """Число для таблиць розмов і подій. Від'ємне й велике: з людьми й групами Telegram не збігається."""
    return -int(hashlib.sha1(conv.encode()).hexdigest()[:15], 16) - 10 ** 15


def num(key):
    return int(db.kv(key) or 0)


def load(key):
    return json.loads(db.kv(key) or "[]")


def remember(key, ids, n=100):
    db.kv(key, json.dumps((load(key) + [i for i in ids if i not in load(key)])[-n:]))


def is_on():
    return db.kv("dm_on") == "1"


def _same(text):
    return re.sub(r"\s+", " ", text or "").strip()


def roles(conv, msgs):
    """Хто написав кожне повідомлення: user, agent, owner (сама в Instagram), via (власниця через агента), auto (автовідповідь),
    share (власниця поширила пост чи фото без слів людині, яка добу не писала: це не розмова)."""
    uid, sent, via = uid_of(conv), set(load(f"dm_sent:{conv}")) | set(load("dm_private")), set(load(f"dm_via_ids:{conv}"))
    texts = {_same(t) for _, t in db.talk(uid, ("d_agent",), n=100, hours=30 * 24)} | {_same(f"{h} {t}") for h in (T.LIVE_HELLO, T.LIVE_HELLO_EVENING) for t in (T.KM_DM_SIZE, T.KM_DM_ORDER, T.KM_DM_PHOTO)}  # якщо номер повідомлення не дійшов до нас
    out, last_in, last_our = [], 0, 0
    for m in msgs:
        if m.get("direction") == "incoming":
            last_in = at(m)
            out.append("user")
        elif m["id"] in via:
            out.append("via")
        elif m["id"] in sent or _same(m.get("message")) in texts:
            out.append("agent")
            last_our = at(m)
        else:
            words = re.sub(r"https?://\S+", "", m.get("message") or "").strip()
            if not words and last_our and at(m) - last_our <= 120:  # наше фото, номер якого не дійшов
                out.append("agent")
            elif not words and at(m) - last_in > DAY:
                out.append("share")
            else:
                out.append("auto" if last_in and at(m) - last_in <= AUTO and "owner" not in out else "owner")  # уже писала сама: це знову вона
    return out


def own_time(msgs, who):
    return max([at(m) for m, w in zip(msgs, who) if w == "owner"], default=0)


# ================== чи можна агентові в цю розмову ==================

def nick_of(c):
    return str(c.get("participantUsername") or "").lstrip("@").lower()


def was_before(conv, msgs):
    """Чи була ця розмова до нового правила. Є сумнів: вважаємо, що була."""
    if len(msgs) >= READ or any(at(m) < num("dm_rule") for m in msgs) or load(f"dm_seen:{conv}") or crm.by_key(f"d:{conv}"):
        return True
    with db.conn() as x:
        return bool(x.execute("SELECT 1 FROM oldchats WHERE conv=?", (conv,)).fetchone())


def may(c, msgs, who):
    """Чи може агент відповідати сам: людина нова й власниця їй не писала, або власниця дозволила і відтоді сама не писала."""
    conv = c["id"]
    hand = max([at(m) for m, w in zip(msgs, who) if w in ("owner", "share")] + [num(f"dm_via:{conv}"), num(f"dm_hand:{conv}")])
    if hand > num(f"dm_hand:{conv}"):
        db.kv(f"dm_hand:{conv}", int(hand))
    if not db.kv(f"dm_who:{conv}"):
        db.kv(f"dm_who:{conv}", "old" if hand or was_before(conv, msgs) else "new")
    ok = num(f"dm_ok:{conv}")
    good = ok > hand if ok else db.kv(f"dm_who:{conv}") == "new" and not hand
    if nick_of(c):
        db.kv(f"dm_shut:{nick_of(c)}", "0" if good else "1")
    return good


def shut_nick(nick):
    """Те саме за ніком, коли розмови під рукою немає (коментарі): чи веде власниця переписку з цією людиною."""
    nick = nick.lstrip("@").lower()
    known = db.kv(f"dm_shut:{nick}")
    if known:
        return known == "1"
    with db.conn() as x:
        return any(x.execute(f"SELECT 1 FROM {t} WHERE lower(nick)=?", (nick,)).fetchone() for t in ("oldchats", "clients"))


async def shut(bot, c, msgs, who, new):
    """Розмову веде власниця: людині нічого не пишемо (на смайлик до сторіс лише ❤), власницю питаємо кнопками. Текст не зберігаємо."""
    conv, now, own, via = c["id"], time.time(), own_time(msgs, who), num(f"dm_via:{c['id']}")
    words = "\n".join(x for x in map(line, new) if x)
    if not words or max(own, via) >= at(new[-1]):
        return
    if emoji_only(new):  # смайлик до сторіс: лише ❤, без слів. Власниця писала за останні 12 годин або обрала «Відповім сама»: нічого
        quiet = now - max(own, via, num(f"dm_no:{conv}")) < T.DM_QUIET * 3600
        if not quiet and now - at(new[-1]) <= LATE and not ANGRY.search("".join(m.get("message") or "" for m in new)):
            await like(conv, new[-1]["id"])
        return
    if (now - own < T.DM_QUIET * 3600 and own >= via) or now - num(f"dm_no:{conv}") < T.DM_QUIET * 3600:
        return  # саме зараз переписується сама: не відволікаємо
    old = json.loads(db.kv(f"dm_hold:{conv}") or "{}")
    ids = [i for i in old.get("ids", []) if i not in [m["id"] for m in new]] + [m["id"] for m in new]
    db.kv(f"dm_hold:{conv}", json.dumps({"ids": ids[-20:], "at": int(at(new[-1])),
                                         "c": {k: c.get(k) for k in ("id", "participantName", "participantUsername")}}))
    await tell(bot, c, words, need=True, choose=True)


async def decide(bot, uid, yes, mid):
    """Кнопки «Дозволити боту» і «Відповім сама» під повідомленням із закритої розмови."""
    target = str(db.kv(f"q:{mid}") or "")
    if not target.startswith("d|"):
        return await posts.say(bot, uid, T.ANSWER_LOST)
    _, conv, name = target.split("|", 2)
    try:
        await bot.edit_message_reply_markup(uid, mid, reply_markup=posts.kb([
            [(T.BTN_GATE_NO, "gd:no") if yes else (T.BTN_GATE_YES, "gd:yes")], [(T.BTN_ANSWER, "ans")], [(T.BTN_CARD, "cl:q")]]))
    except TelegramError as e:
        log.info("gate buttons: %s", e)
    now = int(time.time())
    if not yes:
        db.kv(f"dm_ok:{conv}", "")
        db.kv(f"dm_who:{conv}", "old")
        db.kv(f"dm_no:{conv}", now)
        return await posts.say(bot, uid, T.GATE_SELF.format(name=esc(name)))
    db.kv(f"dm_ok:{conv}", now)
    db.kv(f"dm_no:{conv}", "")
    await posts.say(bot, uid, T.GATE_ALLOWED.format(name=esc(name)) + ("" if is_on() else "\n\n" + T.DM_IS_OFF))
    if not is_on():
        return
    async with _locks.setdefault(conv, asyncio.Lock()):
        hold = json.loads(db.kv(f"dm_hold:{conv}") or "{}")
        db.kv(f"dm_hold:{conv}", "")
        if not hold or now - hold["at"] > LATE:  # на давнє сам не відповідає, чекає наступного
            return
        db.kv(f"dm_seen:{conv}", json.dumps([i for i in load(f"dm_seen:{conv}") if i not in hold["ids"]]))
        try:
            await _handle(bot, hold["c"])
        except Exception as e:
            log.exception("gate")
            remember(f"dm_seen:{conv}", hold["ids"])
            await posts.say(bot, uid, T.GATE_FAIL.format(name=esc(name), why=e if isinstance(e, DMError) else esc(type(e).__name__)))


# ================== увімкнення ==================

async def cmd(update, context):
    arg = (context.args[0] if context.args else "").lower().strip(" .,!?«»\"'")
    await switch(context.bot, update.effective_user.id, {"on": "on", "off": "off", "вкл": "on", "увімкни": "on", "викл": "off", "вимкни": "off"}.get(arg, ""))


async def switch(bot, uid, act):
    if act == "on" and not is_on():
        try:
            await access()
        except DMError as e:
            return await posts.say(bot, uid, T.DM_CANT_ON.format(why=e), posts.kb([[(T.BTN_BIZ_ON, "dm:on")]]))
        now = int(time.time())
        db.kv("dm_from", now)  # старі розмови не чіпаємо
        db.kv("dm_since", iso(now - 60))
        db.kv("dm_bad", "")
        db.kv("dm_on", "1")
    elif act == "off":
        db.kv("dm_on", "")
    await posts.say(bot, uid, T.DM_IS_ON if is_on() else T.DM_IS_OFF,
                    posts.kb([[(T.BTN_BIZ_OFF, "dm:off") if is_on() else (T.BTN_BIZ_ON, "dm:on")]]))


# ================== перевірка нового ==================

async def job(context):
    if not num("dm_rule"):
        db.kv("dm_rule", int(time.time()))  # усе, що було до цієї миті, це давні розмови
    if not is_on() or time.time() < _wait[0]:
        return
    try:
        done = await poll(context.bot)
        db.kv("dm_bad", "")
    except DMError as e:
        return await trouble(context.bot, e)
    if done:
        db.kv("dm_since", done)


async def poll(bot):
    """Повертає, з якого моменту питати наступного разу. Порожньо: щось не доробили, ту саму частину перечитаємо."""
    base = {"accountId": db.kv("dm_acc"), "updatedSince": db.kv("dm_since"), "limit": 50}
    found, cursor, after = {}, "", ""
    for _ in range(10):
        d = await call("GET", "/conversations", params={**base, **({"cursor": cursor} if cursor else {})})
        for c in d.get("data") or []:
            if c.get("id"):
                found[c["id"]] = c
        cursor = (d.get("pagination") or {}).get("nextCursor") or ""
        after = (d.get("sync") or {}).get("nextUpdatedSince") or after
        if not cursor:
            break
    if (d.get("meta") or {}).get("accountsFailed"):
        after = ""
    limit = asyncio.Semaphore(4)

    async def one(c):
        async with limit:
            return await safe(bot, c)
    ok = await asyncio.gather(*(one(c) for c in found.values()), return_exceptions=True)
    for e in ok:
        if isinstance(e, BaseException):
            raise e
    return after if all(ok) else ""


async def safe(bot, c):
    """Одна розмова не зупиняє інших. Після TRIES невдач власниця отримує повідомлення, і йдемо далі."""
    conv, mark = c["id"], str(c.get("updatedAt") or "")
    if mark and db.kv(f"dm_upd:{conv}") == mark:  # Zernio повторює останню хвилину
        return True
    try:
        if not await handle(bot, c):
            return False
    except DMError as e:
        if e.hard or time.time() < _wait[0]:
            raise
        if not await _again(bot, c, e):
            return False
    except Exception as e:
        log.exception("direct")
        if not await _again(bot, c, DMError(esc(type(e).__name__))):
            return False
    _tries.pop(conv, None)
    if mark:
        db.kv(f"dm_upd:{conv}", mark)
    return True


async def _again(bot, c, e):
    n = _tries[c["id"]] = _tries.get(c["id"], 0) + 1
    if n < TRIES:
        return False
    await posts.tell_owners(bot, T.DM_LOST.format(who=person(c), why=e))
    return True


async def trouble(bot, e):
    """Direct недоступний. Про серйозне пишемо одразу, про тимчасове після 20 хвилин, раз на день."""
    now, day = int(time.time()), datetime.now(config.TZ).strftime("%Y-%m-%d")
    if not num("dm_bad"):
        db.kv("dm_bad", now)
    if db.kv("dm_warn") != day and (e.hard or now - num("dm_bad") > 1200):
        db.kv("dm_warn", day)
        await posts.tell_owners(bot, T.DM_TROUBLE.format(why=e))


# ================== реклама ==================

async def from_ad(conv):
    """Чи прийшла людина з реклами за останній тиждень. Не дізнались: не біда, правила про рекламу діють і так."""
    seen = int(db.kv(f"dm_ad:{conv}") or 0)
    if not seen:
        try:
            r = (await call("GET", f"/conversations/{quote(conv, safe='')}", params={"accountId": db.kv("dm_acc")})).get("referral") or {}
        except DMError as e:
            log.warning("referral: %s", e)
            return False
        if r.get("kind") != "ad":
            return False
        seen = instagram._ts(r.get("capturedAt")) or int(time.time())
        db.kv(f"dm_ad:{conv}", int(seen))
        db.kv(f"dm_adid:{conv}", str(r.get("adId") or ""))
    return time.time() - seen < 7 * DAY


def ad_models(conv=""):
    """Моделі, на які йде реклама; conv: людина прийшла з реклами, тоді моделі саме тієї реклами. Запуск реклами (adpost.py) підставляє сюди свій список."""
    return T.AD_MODELS


def ad_rules(came, conv=""):
    """Правила про рекламу: лише для тих, хто прийшов саме з неї. Решті моделей не підставляємо: нехай скажуть самі."""
    keys = ad_models(conv) if came else []
    names = [f"{T.PRODUCTS[k][0]} ({k})" for k in keys if k in T.PRODUCTS]
    return "\n\n" + T.BRAIN_AD.format(colors=T.BRAIN_AD_TRIO if set(keys) == set(T.AD_TRIO) else T.BRAIN_AD_COLORS, models="; ".join(names), came=T.BRAIN_AD_CAME if came else "") if names else ""


# ================== дані для відправки ==================
SHIP = re.compile(r"(?<!\w)(?:відділен|поштомат|отделен|індекс|индекс|адрес|вул\b|вулиц)", re.I)


def form_of(conv):
    """Чи просили вже в людини дані: [коли, {модель: розмір}, її слова, чи дані вже надійшли]. Пам'ятаємо 3 дні."""
    f = json.loads(db.kv(f"dm_form:{conv}") or '[0, {}, "", false]')
    return f if time.time() - f[0] < 3 * DAY else None


SIZE = re.compile(r"(?<!\w)(2XL|3XL|XXL|XL|[SML])(?!\w)")


def letters(text):
    return SIZE.findall(text.upper().translate(str.maketrans("МХЛС", "MXLS")))


def sizes_of(key):
    """Розміри моделі в наявності, як написано в описі: ["M", "L"] або ["M/L"]. Через риску це один розмір на обидва."""
    m = re.search(r"<b>(?:У наявності|Розміри):</b>([^\n<]*)", T.PRODUCTS[key][1])
    return [x.strip() for x in m[1].split(",") if x.strip()] if m else []


def one_size(keys):
    """«M/L», якщо мова про одну модель і в неї єдиний розмір через риску: вибирати між M і L нема чого."""
    got = sizes_of(keys[0]) if len(keys) == 1 and keys[0] in T.PRODUCTS else []
    return got[0] if len(got) == 1 and "/" in got[0] else ""


PICK = re.compile(r"як(?:ий|ого|ому) (?:саме )?розмір|підберу вам розмір|(?<!\w)[SMLСМЛ]\s*(?:,|чи|або)\s*[SMLСМЛ](?!\w)[^.!?]*\?", re.I)
AGREE = re.compile(r"(?<!\w)(?:так|беру|підходить|підійде|підошл\w*|оформл\w+|замов\w+|давайте)(?!\w)", re.I)


def no_pick(answer):
    """Без речень, які просять обрати чи підібрати розмір: коли розмір єдиний."""
    return re.sub(r"[^.!?\n]+[.!?❤✨🫶]*", lambda m: "" if PICK.search(m[0]) else m[0], answer).strip()


def chosen(old, keys, *texts):
    """Додає обрані моделі з розміром. Розмір беремо з відповіді агента, а якщо там немає, зі слів людини."""
    found = [letters(t) for t in texts]
    size = next((x[0] for x in found if len(set(x)) == 1), "")

    def fit(k):
        both = [x for x in sizes_of(k) if "/" in x]
        if len(both) == 1 and len(sizes_of(k)) == 1:
            return both[0]
        named = [x for x in both for t in texts if x in t.upper().translate(str.maketrans("МХЛС", "MXLS"))]
        mine = named or [x for x in both if size in x.split("/")]
        return (mine[0] if len(set(mine)) == 1 else "") if both else size
    return {**old, **{k: fit(k) or old.get(k, "") for k in keys}}


def form_line(conv):
    """Що саме обрала людина: рядок для власниці поруч із її даними."""
    f = form_of(conv)
    return T.DM_CHOSE.format(what=esc("; ".join(T.PRODUCTS[k][0] + (f", розмір {s}" if s else "") for k, s in f[1].items() if k in T.PRODUCTS) or "?"), text=esc(f[2])) if f else ""


def grid_of(keys):
    """Розмірна сітка з опису моделі, як є: усі розміри, нічого не пропущено. Немає замірів: порожньо."""
    found = {}
    for k in keys:
        m = re.search(r"<b>Розмірна сітка</b>\n(.*?)</blockquote>", T.PRODUCTS[k][1], re.S)
        if m:
            rows = m[1].replace("півобхват грудей", "груди").replace("півобхват стегон", "стегна").strip()
            found.setdefault(rows, T.SIZES_OF.get(k) or f"«{T.PRODUCTS[k][0]}»")
    return "\n\n".join(T.LIVE_SIZES.format(what=what) + "\n\n" + rows.replace("\n", "\n\n") for rows, what in list(found.items())[:2])


# ================== розмова ==================

def file_of(m):
    kinds = [str((a or {}).get("type") or "") for a in m.get("attachments") or []]
    return T.DM_FILES.get(kinds[0].lower(), T.DM_FILE) if kinds else ""


def visual(m):
    """Надіслала відео, фото чи допис: те, на чому може бути піжама."""
    kind = str(((m.get("attachments") or [{}])[0] or {}).get("type") or "").lower()
    return file_of(m) in (T.DM_FILES["video"], T.DM_FILES["photo"], T.DM_FILE) and kind != "sticker" and not m.get("storyReply")


def bare(m):
    """Відео, фото чи допис без жодного слова."""
    return visual(m) and not (m.get("message") or "").strip() and not m.get("isStoryMention")


async def captions(msgs):
    """Підписи дописів, які надіслала людина: {номер повідомлення: підпис}. Саме відео чи фото агент не бачить.
    Підпис приходить разом із дописом (title), а якщо ні, шукаємо допис серед своїх за номером (mediaId)."""
    out = {}
    for m in msgs:
        if not visual(m):
            continue
        a = m["attachments"][0] or {}
        load_ = a.get("payload") if isinstance(a.get("payload"), dict) else {}
        text = str(a.get("title") or load_.get("title") or "").strip()
        media = str(a.get("mediaId") or load_.get("reel_video_id") or load_.get("ig_post_media_id") or "")
        if not text and media.isdigit():
            known = db.kv(f"dm_cap:{media}")
            if known is None:
                try:
                    d = await call("GET", "/metrics/posts", params={"platformPostId": media, "include": "post", "metrics": "views"})
                    known = next((str((x.get("post") or {}).get("content") or "") for x in d.get("data") or [] if str(x.get("platformPostId")) == media), "")
                    if known:
                        db.kv(f"dm_cap:{media}", known[:2000])
                except DMError as e:  # не дізнались: спитаємо в людини
                    log.warning("caption: %s", e)
            text = (known or "").strip()
        # Що саме передає Instagram (без слів людини): видно через конектор, щоб перевірити наживо
        db.kv("dm_att", json.dumps({"type": a.get("type"), "was": a.get("originalType"), "fields": sorted(a), "title": bool(a.get("title")), "media": bool(media), "found": bool(text)}))
        if text:
            out[m["id"]] = text
    return out


def no_digits(text):
    """Підпис для Claude: ціна й розміри в старому дописі могли змінитись, тому цифр звідти не даємо."""
    return re.sub(r"\s+", " ", re.sub(r"\d+", "", LINKS.sub("", text.replace("#", " ")))).strip()[:700]


LINKS = re.compile(r"https?://\S+|@\w+")


def told(m, caps):
    """Повідомлення для Claude: те саме, що line, і підпис допису або чесне «не видно»."""
    x = line(m)
    if not visual(m):
        return x
    cap = no_digits(caps.get(m["id"], ""))
    return x.replace(f"({file_of(m)})", f"({file_of(m)}; " + (T.DM_CAP.format(text=cap) if cap else T.DM_NO_CAP) + ")", 1)


def line(m):
    """Повідомлення словами: для власниці й копії."""
    note = T.DM_MENTION if m.get("isStoryMention") else T.DM_STORY if m.get("storyReply") else file_of(m)
    return " ".join(x for x in (f"({note})" if note else "", (m.get("message") or "").strip()) if x)


def emoji_only(new):
    """Реакція на сторіс самими смайликами."""
    text = "".join(m.get("message") or "" for m in new).strip()
    return all(m.get("storyReply") and not file_of(m) for m in new) and bool(text) and not re.search(r"\w", text)


def past(msgs, who, now, caps):
    """Попередня розмова для Claude. Давніші за добу дані для відправки не показуємо."""
    out = []
    for m, w in zip(msgs, who):
        x = line(m)
        if x and now - at(m) < PAST:
            if w == "user" and now - at(m) > DAY and SHIP.search(x):
                x = T.OC_HIDDEN
            elif w == "user" and now - at(m) < DAY:
                x = told(m, caps)
            out.append(({"via": "owner", "share": "owner", "auto": "agent"}.get(w, w), x))
    return out[-16:]


async def handle(bot, c):
    async with _locks.setdefault(c["id"], asyncio.Lock()):
        return await _handle(bot, c, wait=True)


async def _handle(bot, c, wait=False):
    """False: людина щойно надіслала відео без слів, зачекаймо на її питання. Нічого ще не записано, наступна перевірка почне спочатку."""
    conv = c["id"]
    uid, start, seen = uid_of(conv), num("dm_from"), set(load(f"dm_seen:{conv}"))
    msgs = await read(conv)
    who = roles(conv, msgs)
    fresh = [(m, w) for m, w in zip(msgs, who) if at(m) >= start and m["id"] not in seen]
    new = [m for m, w in fresh if w == "user"]
    if wait and new and bare(new[-1]) and time.time() - at(new[-1]) < PAIR:
        return False
    if new:
        db.kv(f"dm_in:{conv}", max(num(f"dm_in:{conv}"), at(new[-1])))
    known = bool(db.talk(uid, ("d_agent",), n=1, hours=DAY // 3600 * 7))
    for m, w in fresh:  # що власниця написала сама, видно в копії розмови
        if w == "owner" and known and m.get("message"):
            db.say_add(uid, "d_owner", m["message"][:brain.MAX_TEXT])
    allowed = bool(fresh) and may(c, msgs, who)  # до запису dm_seen: перша зустріч вирішує, чи людина нова
    if new and allowed:
        await talk(bot, c, uid, msgs, who, new)
    elif new:
        await shut(bot, c, msgs, who, new)
    remember(f"dm_seen:{conv}", [m["id"] for m, _ in fresh])
    return True


def replies(uid):
    """Скільки повідомлень агент написав людині за добу. Сердечка, фото, розмірну сітку й подяку за замовлення не рахуємо."""
    with db.conn() as c:
        return c.execute("SELECT COUNT(*) FROM dialog WHERE user_id=? AND role='d_agent' AND at>? AND text<>? AND text NOT LIKE ? AND text NOT LIKE ? AND text NOT LIKE ?",
                         (uid, int(time.time()) - DAY, T.DM_LIKED, T.DM_PHOTO.split("{")[0] + "%", "%" + T.LIVE_SIZES.split("{")[0] + "%", "%" + T.LIVE_THANKS)).fetchone()[0]


def night():
    h = datetime.now(config.TZ).hour
    return h >= T.DM_NIGHT[0] or h < T.DM_NIGHT[1]


GRID = re.compile(r"(?<!\w)(?:сітк\w*|замір\w*|таблиц\w+ розмір\w*)", re.I)


ASK_DATA = re.compile(r"дан(?:і|их) для відправ|прізвищ|номер\w* (?:відділен|поштомат)", re.I)


POLITE = re.compile(r"\W*(?:(?:добре|ок|окей|гаразд|зрозуміло|дякую|щиро|дуже|вам|навзаєм|і|буду|чекати|чекаю|гарного|вечора|дня|на добраніч)\W*)+", re.I)


def no_ask(answer):
    """Дані для відправки просить лише програма, і один раз: такі речення Claude прибираємо."""
    return re.sub(r"[^.!?\n]+[.!?❤✨🫶]*", lambda m: "" if ASK_DATA.search(m[0]) else m[0], answer).strip()


def finish(answer, d, conv, now):
    """Далі пише власниця. Повертає (що сказати людині, чи замовкнути до її слів)."""
    if d.get("order") or d.get("pause"):
        last = T.LIVE_NIGHT if night() else T.LIVE_THANKS
        return (answer + "\n\n" if answer and not d.get("pause") else "") + last, bool(d.get("pause")) or night()  # після замовлення людина може ще щось спитати: відповідаємо далі
    if answer.rstrip(" ❤✨🫶").endswith("?"):  # агент сам щось спитав: розмова триває
        return answer, False
    if night():  # «напишу зранку» і далі говорити не можна
        return (answer + "\n\n" if answer else "") + T.LIVE_NIGHT, True
    if now - num(f"dm_said:{conv}") < DAY // 2:  # «хвилинку» лише раз за розмову
        return answer, False
    db.kv(f"dm_said:{conv}", int(now))
    return (answer + "\n\n" if answer else "") + T.LIVE_WAIT, False


async def talk(bot, c, uid, msgs, who, new):
    conv, now, own, via = c["id"], time.time(), own_time(msgs, who), num(f"dm_via:{c['id']}")
    if max(own, via) >= at(new[-1]):
        return  # власниця вже відповіла сама
    words = "\n".join(x for x in map(line, new) if x)
    if brain.PRIVATE.search(words):  # під номером телефону Instagram додає свою картку: власниці вона не потрібна
        words = re.sub(rf"(?m)^\({re.escape(T.DM_FILE)}\) ?\n?", "", words).strip()
    text = "\n".join((m.get("message") or "").strip() for m in new).strip()
    if not words:  # реакція або те, чого Instagram не показує
        return
    key = "dm-" + hashlib.sha1(new[-1]["id"].encode()).hexdigest()
    form = form_of(conv)
    if num(f"dm_end:{conv}") > max(own, via, num(f"dm_ok:{conv}")):  # агент своє сказав: далі лише власниця
        if re.search(r"\w", words) and not POLITE.fullmatch(words):  # «добре», «дякую»: видно в копії розмови, окремо не турбуємо
            await tell(bot, c, words, need=True)
            if form and not form[3] and (brain.PRIVATE.search(words) or SHIP.search(words)):  # дані для відправки прийшли вже після паузи
                db.kv(f"dm_form:{conv}", json.dumps([int(form[0]), form[1], form[2], True]))
                crm.order(f"d:{conv}", str(c.get("participantName") or c.get("participantUsername") or ""), str(c.get("participantUsername") or ""),
                          T.CL_FROM_AD if db.kv(f"dm_ad:{conv}") else T.CL_FROM_DM, form[1], words)
        db.say_add(uid, "d_user", words[:brain.MAX_TEXT])
        return await copy(bot, c, uid)
    if emoji_only(new):
        if now - at(new[-1]) <= LATE:
            await story(bot, c, uid, words, text, new[-1]["id"], key)
        return
    if now - at(new[-1]) > LATE or all(m.get("isStoryMention") for m in new):
        await tell(bot, c, words, need=True)  # давнє або згадка в сторіс: людині нічого не пишемо
        db.say_add(uid, "d_user", words[:brain.MAX_TEXT])
        return await copy(bot, c, uid)
    full, after = replies(uid) >= T.DM_LIMIT, bool(form and form[3])  # денний ліміт вичерпано; замовлення з даними вже є
    if after and POLITE.fullmatch(words):  # «добре», «дякую» після замовлення: лише ❤
        db.say_add(uid, "d_user", words[:brain.MAX_TEXT])
        if await like(conv, new[-1]["id"]):
            db.say_add(uid, "d_agent", T.DM_LIKED)
        return await copy(bot, c, uid)
    day = [m for m, w in zip(msgs, who) if w == "user" and now - at(m) < DAY]
    caps = await captions(day)
    note = T.DM_CAP_OWNER.format(text=" / ".join(dict.fromkeys(caps[m["id"]][:200] for m in new if m["id"] in caps))) if any(m["id"] in caps for m in new) else ""
    answer, keys, need, ai, d = "", [], True, False, {}
    ask, picked, grid = False, {}, ""
    files = [m for m in new if file_of(m)]
    blind = [m for m in files if m["id"] not in caps]  # що на них, агент не знає
    came = await from_ad(conv)
    if came and any(file_of(m) != T.DM_FILE for m in day if visual(m)):  # надіслала своє відео чи фото: питає про нього, а не про рекламу
        came = False
    lost = bool(blind) and not (came and ad_models(conv) and text)  # рекламний допис із питанням: знаємо, про що він
    known = all(map(visual, files)) and not (form and blind)  # голосові й файли, а також фото після прохання про дані (квитанція): одразу власниці
    if known and (text or not blind) and len(words) <= brain.MAX_TEXT and not brain.PRIVATE.search(words) and brain.left_today(uid):
        first = msgs.index(new[0])
        before = past(msgs[:first], who[:first], now, caps)
        km = json.loads(db.kv(f"dm_note:{str(c.get('participantUsername') or '').lstrip('@').lower()}") or '[0, ""]')
        if now - km[0] < 7 * DAY:  # розмова почалась із коментаря під постом
            before = [("user", km[1])] + before
        try:
            answer, keys, need, d = await brain.reply_live("\n".join(x for x in (told(m, caps) for m in new) if x), before, T.BRAIN_DIRECT + ad_rules(came, conv) + (
                "\n\n" + T.BRAIN_AFTER.format(what="; ".join(T.PRODUCTS[k][0] + (f", розмір {x}" if x else "") for k, x in form[1].items() if k in T.PRODUCTS) or "?") if after else ""))
            ai, answer = True, no_ask(answer)
            if brain.quiet(d):
                db.say_add(uid, "d_skip", "", ai=1)  # особисте чи реклама: мовчимо, текст не зберігаємо
                return
        except brain.BrainError as e:  # людина збою не бачить: повідомлення йде власниці
            await brain.warn(bot, e)
    elif known and blind and not text and not any(brain.PRIVATE.search(m.get("message") or "") for m in day) and not any(
            _same(t).endswith(T.LIVE_WHICH) for _, t in db.talk(uid, ("d_agent",), n=3)):  # лише відео чи фото, підпису немає: не вгадуємо, питаємо; власниця теж отримає повідомлення
        answer = T.LIVE_WHICH
    about = keys or (list(form[1]) if form else [])
    one = one_size(about) if ai and not d.get("pause") else ""
    if one and set(letters(text)) - set(one.split("/")):  # назвала інший розмір, наприклад XL: про це відповідає Claude
        one = ""
    if one:
        rest = no_pick(answer)
        if rest != answer and not d.get("form"):  # Claude таки попросив обрати між M і L
            if AGREE.search(text) and not re.search(r"(?<!\w)не(?!\w)", text, re.I) and ("?" not in text or "замов" in text.lower()):
                d, rest = {**d, "form": True, "order": False}, ""
            else:
                rest = (rest + "\n\n" if rest else "") + T.LIVE_ONE.format(size=one)
        answer = rest
        if d.get("form") and not d.get("sizes"):
            keys = about
            ok = (T.LIVE_ONE_WAIT if form else T.LIVE_ONE_OK).format(size=one)
            answer = ok + "\n\n" + answer if answer and "?" in text else ok
    if ai and d.get("sizes") and len(about) == 1:
        keys = about
    if ai and d.get("sizes") and keys:
        grid = grid_of(keys)
        if grid:
            answer = "" if re.search(r"\d\s*см|вище", answer) else answer  # сітку дає програма, свою Claude не пише
            half = T.LIVE_SIZES_HALF if "груди" in grid else ""  # у trio_lucky заміри повними обхватами
            answer = "\n\n".join(x for x in (answer, grid, " ".join(x for x in (half, "" if d.get("form") else T.LIVE_SIZES_AFTER if after else T.LIVE_SIZES_ONE.format(size=one) if one else T.LIVE_SIZES_ASK) if x)) if x)
            need = bool(d.get("to_owner") or d.get("order"))
        else:  # замірів цієї моделі в агента немає
            answer, need = "", True
    if not ai and form and brain.PRIVATE.search(words):  # просили дані для відправки, і людина їх надіслала
        d = {"order": True}
        if GRID.search(text):  # заразом просить розмірну сітку
            answer = grid = grid_of(list(form[1]))
    elif ai and not d.get("pause") and (d.get("form") or (d.get("order") and not form and keys and not SHIP.search(words))):
        picked = chosen(form[1] if form else {}, keys, answer, text)
        if form and form[3]:  # дані вже є: це ще одна річ до замовлення
            d, need, answer = {**d, "order": True}, True, ""
        else:
            ask, asks = True, need and bool(d.get("to_owner")) and "?" in text
            answer = (answer or T.LIVE_FORM_AGAIN) if form else (answer + "\n\n" if answer else "") + T.LIVE_FORM  # дані просимо один раз
            need = False
            if asks:  # заразом спитала те, чого агент не знає
                await tell(bot, c, words, need=True)
                answer += "\n\n" + T.LIVE_FORM_ASK
    more = after and bool(d.get("order")) and (not picked or picked == form[1])  # дані вже були: це їх доповнення, а не нове замовлення
    if more and "?" in text and not answer:
        more, d = False, {**d, "order": False}
    if full and not grid and not (d.get("order") and not more):  # ліміт: далі лише сітка й подяка за замовлення
        if (answer or need) and not brain.liked(d):
            answer, need, ask, keys = "", True, False, []
            if d.get("pause"):
                db.kv(f"dm_end:{conv}", int(time.time()))
    elif full:
        answer, ask, d = grid, False, {**d, "photo": False}
    last = await read(conv, 10)
    if max(own_time(last, roles(conv, last)), num(f"dm_via:{conv}")) >= at(new[-1]) or num(f"dm_no:{conv}") >= int(now):  # поки Claude думав, власниця відповіла сама
        return
    last_our = next((m.get("message") for m, w in zip(reversed(msgs), reversed(who)) if w == "agent" and m.get("message")), "")
    if ai and not need and not grid and (brain.liked(d) or (answer and not d.get("photo") and "?" not in answer and _same(answer) == _same(brain.HELLO.sub("", last_our or "", count=1)))):
        db.say_add(uid, "d_user", words[:brain.MAX_TEXT], ai=1)  # того самого вдруге не пишемо, ставимо ❤
        db.log_ev(uid, "ai_q", "dm")
        if await like(conv, new[-1]["id"]):
            db.say_add(uid, "d_agent", T.DM_LIKED)
        return await copy(bot, c, uid)
    if ai and lost and not need:  # відповіли, але самого відео не бачили: нехай власниця гляне
        await tell(bot, c, words, need=True, more=note)
    if need:
        if form and d.get("order"):
            db.kv(f"dm_form:{conv}", json.dumps([int(form[0]), picked or form[1], form[2], True]))
        await tell(bot, c, words, need=True, more=note)
        if d.get("order") and not more:
            crm.order(f"d:{conv}", str(c.get("participantName") or c.get("participantUsername") or ""), str(c.get("participantUsername") or ""),
                      T.CL_FROM_AD if db.kv(f"dm_ad:{conv}") else T.CL_FROM_DM, picked or (form[1] if form else {}) or chosen({}, keys, answer, text), words)
        answer, over = (answer, False) if more or (full and not d.get("order")) else finish(answer, d, conv, now)
        if over:
            db.kv(f"dm_end:{conv}", int(time.time()))
    db.say_add(uid, "d_user", words[:brain.MAX_TEXT], ai=int(ai))
    if ai:
        db.log_ev(uid, "ai_q", "dm")
    if more and not answer and await like(conv, new[-1]["id"]):  # «дякую» вже казали
        db.say_add(uid, "d_agent", T.DM_LIKED)
    if answer:
        if brain.HELLO.match(text) or not any(w in ("agent", "owner", "via") and now - at(m) < DAY for m, w in zip(msgs, who)):
            answer = brain.hello(answer)
        answer = cut(answer, MAX)
        rid = db.say_add(uid, "d_agent", answer)  # до відправки: навіть без номера впізнаємо своє повідомлення
        try:
            remember(f"dm_sent:{conv}", await send(conv, answer, key))
            if ask:
                db.kv(f"dm_form:{conv}", json.dumps([int(now), picked, " / ".join(x for x in (form[2] if form else "", words[:200]) if x)[-400:], False]))
            if keys and (d.get("photo") or (PHOTO.search(text) and "?" not in answer)):
                await photos(bot, c, uid, words, keys, key)
        except DMError as e:
            with db.conn() as x:
                x.execute("DELETE FROM dialog WHERE id=?", (rid,))
            await tell(bot, c, words, need=True, why=e)
    await copy(bot, c, uid)


async def story(bot, c, uid, words, text, mid, key):
    """Реакція на сторіс самими смайликами: тепла фраза раз на добу, інакше лише ❤. На сумне й сердите: ❤ або тиша."""
    conv, now = c["id"], int(time.time())
    last = json.loads(db.kv(f"dm_st:{conv}") or '[0, ""]')
    db.say_add(uid, "d_user", words)
    if SAD.search(text) or now - last[0] < DAY:
        if not ANGRY.search(text) and await like(conv, mid):
            db.say_add(uid, "d_agent", T.DM_LIKED)
        return await copy(bot, c, uid)
    evening = not 5 <= datetime.now(config.TZ).hour < 18
    kind = "laugh" if LAUGH.search(text) else "evening" if evening else "day"
    said = {"laugh": T.STORY_LAUGH, "evening": T.STORY_EVENING + T.STORY_WARM, "day": T.STORY_DAY + T.STORY_WARM}[kind]
    n = num(f"dm_st_n:{kind}")
    phrase = said[n % len(said)]
    if phrase == last[1]:
        n += 1
        phrase = said[n % len(said)]
    rid = db.say_add(uid, "d_agent", phrase)
    try:
        remember(f"dm_sent:{conv}", await send(conv, phrase, key))
    except DMError as e:  # подяка не варта тривоги: власниці про неї не пишемо
        log.warning("story: %s", e)
        with db.conn() as x:
            x.execute("DELETE FROM dialog WHERE id=?", (rid,))
        return
    db.kv(f"dm_st_n:{kind}", n + 1)
    db.kv(f"dm_st:{conv}", json.dumps([now, phrase]))
    db.log_ev(uid, "story", "dm")
    await copy(bot, c, uid)


async def photos(bot, c, uid, words, keys, key):
    """Людина просила фото. Одна модель: усі її фото, кілька: по одному. Не вийшло: просимо власницю."""
    files = [f for k in keys for f in (instagram.model_photos(k) if len(keys) == 1 else instagram.model_photos(k)[:1])][:3]
    try:
        if not files or not config.PUBLIC_URL:
            raise DMError(T.DM_NO_PHOTO)
        for i, f in enumerate(files):
            remember(f"dm_sent:{c['id']}", await send(c["id"], "", f"{key}-f{i}", photo=f"{config.PUBLIC_URL}/foto/{os.path.basename(f)}"))
        db.say_add(uid, "d_agent", T.DM_PHOTO.format(names=", ".join(T.PRODUCTS[k][0] for k in keys)))
    except DMError as e:
        await tell(bot, c, words, need=True, why=T.DM_PHOTO_FAIL.format(why=e))


def cut(text, n):
    """Обрізає по реченню або слову."""
    if len(text) <= n:
        return text
    part = text[:n]
    p = max(part.rfind(x) for x in (". ", "! ", "? ", "\n"))
    return part[:p + 1].strip() if p > n // 2 else part.rsplit(" ", 1)[0]


# ================== власниці ==================

def person(c):
    nick = str(c.get("participantUsername") or "").lstrip("@")
    name = esc(c.get("participantName") or nick or T.DM_NOBODY)
    return f"<a href=\"https://www.instagram.com/{esc(nick)}\">{name}</a> (@{esc(nick)})" if nick else f"<b>{name}</b>"


async def tell(bot, c, words, need=False, why=None, choose=False, more=""):
    """Питання власниці з кнопкою ➕. need: якщо не дійшло нікому, спробуємо все спочатку. choose: чи пускати агента в розмову."""
    name = str(c.get("participantName") or c.get("participantUsername") or T.DM_NOBODY)
    text, ok = (T.DM_ASK if choose else T.DM_QUESTION).format(who=person(c), text=esc(words[:3000]) + esc(more) + form_line(c["id"])) + (T.DM_NOT_SENT.format(why=why) if why else ""), False
    mark = hashlib.sha1((words + str(why or "")).encode()).hexdigest()
    db.kv(f"dm_nick:{c['id']}", str(c.get("participantUsername") or "").lstrip("@"))  # для картки клієнта
    old = json.loads(db.kv(f"dm_told:{c['id']}") or '["", 0]')
    if old[0] == mark and time.time() - old[1] < 300:  # повтор після збою: друге таке саме не шлемо
        return True
    for a in config.ADMIN_IDS:
        try:
            m = await posts.say(bot, a, text, posts.kb(([[(T.BTN_GATE_YES, "gd:yes")], [(T.BTN_GATE_NO, "gd:no")]] if choose else []) + [[(T.BTN_ANSWER, "ans")], [(T.BTN_CARD, "cl:q")]]))
            db.kv(f"q:{m.message_id}", f"d|{c['id']}|{name}")
            ok = True
        except TelegramError as e:
            log.warning("direct to owner: %s", e)
    if ok:
        db.kv(f"dm_told:{c['id']}", json.dumps([mark, int(time.time())]))
        db.log_ev(uid_of(c["id"]), "dm_q", "dm")
    elif need:
        raise RuntimeError("owner unreachable")
    return ok


async def owner_answer(bot, msg, target):
    """Власниця відповіла в Telegram: її слова йдуть людині в Direct."""
    _, conv, _ = target.split("|", 2)
    if not msg.text:
        return await posts.say(bot, msg.chat_id, T.DM_ONLY_TEXT)
    gone = time.time() - num(f"dm_in:{conv}")
    if gone > 7 * DAY:
        return await posts.say(bot, msg.chat_id, T.DM_WEEK)
    text, parts = msg.text, []
    while text:
        part = cut(text, MAX)
        parts.append(part)
        text = text[len(part):].strip()
    for i, part in enumerate(parts):
        try:
            ids = await send(conv, part, f"dm-own-{msg.chat_id}-{msg.message_id}-{i}", human=gone > DAY - 300)
        except DMError as e:
            return await posts.say(bot, msg.chat_id, (T.DM_ANSWER_PART if i else T.DM_ANSWER_FAIL).format(why=e))
        remember(f"dm_via_ids:{conv}", ids)
        db.kv(f"dm_via:{conv}", int(time.time()))
        db.say_add(uid_of(conv), "d_owner", part)
    await posts.say(bot, msg.chat_id, T.DM_ANSWER_OK)


async def copy(bot, c, uid):
    """Одна розмова за день = одне повідомлення без звуку, яке доповнюється."""
    today = datetime.now(config.TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    with db.conn() as x:
        rows = [tuple(r) for r in x.execute("SELECT role, text FROM dialog WHERE user_id=? AND at>=? AND role IN ('d_user','d_agent','d_owner') ORDER BY id",
                                            (uid, int(today.timestamp()))).fetchall()]
    lines, size = [], 0
    for role, text in reversed(rows):
        size += len(text[:700]) + 12
        if size > 3500:
            lines.append("…")
            break
        lines.append(f"<b>{T.DM_WHO[role]}:</b> {esc(text[:700])}")
    text = T.DM_COPY.format(who=person(c) + (T.DM_FROM_AD if db.kv(f"dm_ad:{c['id']}") else ""), date=f"{today:%d.%m}", rows="\n\n".join(reversed(lines)))
    for a in config.ADMIN_IDS[:1]:
        old = json.loads(db.kv(f"dm_copy:{c['id']}") or "{}")
        try:
            if old.get("day") == f"{today:%Y-%m-%d}":
                try:
                    await bot.edit_message_text(text, chat_id=a, message_id=old["mid"], parse_mode=posts.HTML, disable_web_page_preview=True)
                    return
                except BadRequest as e:
                    if "not modified" in str(e).lower():
                        return
            m = await bot.send_message(a, text, parse_mode=posts.HTML, disable_web_page_preview=True, disable_notification=True)
            db.kv(f"dm_copy:{c['id']}", json.dumps({"day": f"{today:%Y-%m-%d}", "mid": m.message_id}))
        except TelegramError as e:
            log.warning("direct copy: %s", e)


def add_handlers(app):
    app.job_queue.run_repeating(job, interval=EVERY, first=30, job_kwargs={"max_instances": 1, "coalesce": True, "misfire_grace_time": 60})
