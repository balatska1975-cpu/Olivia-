"""Відповіді на коментарі під постами в Instagram через Zernio (API v2, спільне з direct.py). Думає Claude (brain.reply_comment).
Коротка відповідь під постом; замовлення й фото: одне повідомлення в Direct і «Написала вам у Дірект»; скарги й невідоме власниці з ➕.
Zernio оновлює коментарі до 10 хвилин, тому пост, де змінилась їх кількість, перечитуємо ще HOT секунд.
Лише нові коментарі після ввімкнення. Де власниця вже відповіла сама, мовчимо."""
import hashlib
import json
import logging
import re
import time
from datetime import datetime
from urllib.parse import quote

from telegram.error import TelegramError

import brain
import config
import db
import direct
import posts
import texts as T
from direct import DMError

log = logging.getLogger("agent.comments")
esc = posts.esc
EVERY = 120
HOT = 25 * 60        # стільки ще перечитуємо пост після зміни кількості коментарів
FRESH = 5            # найновіші пости читаємо раз на 10 хвилин завжди
AT_ONCE = 10         # відповідей за один прохід: щоб Instagram не вважав це спамом
LATE = 86400         # давніший коментар (агент не працював) передаємо власниці
TRIES = 5
LINK = re.compile(r"https?://|www\.|t\.me/|\b[\w-]+\.(?:com|ua|net|org|shop|store|ru)\b", re.I)
_tries = {}


def is_on():
    return db.kv("km_on") == "1"


def uid_of(c):
    f = c.get("from") or {}
    return direct.uid_of("k:" + str(f.get("id") or f.get("username") or c["id"]))


def name_of(c):
    f = c.get("from") or {}
    return str(f.get("username") or f.get("name") or T.DM_NOBODY).lstrip("@")


def ours(c):
    f = c.get("from") or {}
    return bool(f.get("isOwner")) or str(f.get("username") or "").lstrip("@").lower() == T.IG_NAME


def at(c):
    return direct.instagram._ts(c.get("createdTime"))


def key(kind, cid):
    return f"km-{kind}-" + hashlib.sha1(cid.encode()).hexdigest()


# ================== Zernio ==================

async def post_list(limit=50):
    d = await direct.call("GET", "/comments/posts", params={"accountId": db.kv("dm_acc"), "limit": limit})
    if (d.get("meta") or {}).get("accountsFailed"):
        raise DMError(T.IG_WHY_ZERNIO)
    return [p for p in d.get("data") or [] if p.get("id") and not p.get("isAd")]


async def read(post):
    """Коментарі поста з відповідями під ними."""
    out, cursor = [], ""
    for _ in range(3):
        d = await direct.call("GET", "/comments", params={"accountId": db.kv("dm_acc"), "postId": post["id"], "limit": 100, **({"cursor": cursor} if cursor else {})})
        out += [c for c in d.get("data") or [] if c.get("id")]
        cursor = (d.get("pagination") or {}).get("nextCursor") or ""
        if not cursor:
            break
    return out


async def reply(cid, text, k):
    await direct.call("POST", f"/comments/{quote(cid, safe='')}/replies", {"text": text}, key=k)


async def private(cid, text):
    """Одне повідомлення в Direct у відповідь на коментар. Запам'ятовуємо його, щоб Direct не вважав його словами власниці."""
    d = await direct.call("POST", f"/comments/{quote(cid, safe='')}/private-replies", {"text": text}, key=key("dm", cid))
    if d.get("messageId"):
        direct.remember("dm_private", [str(d["messageId"])], 300)


# ================== увімкнення ==================

async def cmd(update, context):
    arg = (context.args[0] if context.args else "").lower().strip(" .,!?«»\"'")
    await switch(context.bot, update.effective_user.id, {"on": "on", "off": "off", "вкл": "on", "увімкни": "on", "викл": "off", "вимкни": "off"}.get(arg, ""))


async def switch(bot, uid, act):
    if act == "on" and not is_on():
        try:
            db.kv("dm_acc", await direct.account_id())
            known = {p["id"]: p.get("commentCount") or 0 for p in await post_list()}
        except DMError as e:
            return await posts.say(bot, uid, T.KM_CANT_ON.format(why=e), posts.kb([[(T.BTN_BIZ_ON, "km:on")]]))
        db.kv("km_from", int(time.time()))  # старі коментарі не чіпаємо
        db.kv("km_counts", json.dumps(known))
        db.kv("km_hot", "{}")
        db.kv("km_bad", "")
        db.kv("km_on", "1")
    elif act == "off":
        db.kv("km_on", "")
    await posts.say(bot, uid, T.KM_IS_ON if is_on() else T.KM_IS_OFF,
                    posts.kb([[(T.BTN_BIZ_OFF, "km:off") if is_on() else (T.BTN_BIZ_ON, "km:on")]]))


# ================== перевірка нового ==================

async def job(context):
    if not is_on() or time.time() < direct._wait[0]:
        return
    try:
        await poll(context.bot)
        db.kv("km_bad", "")
    except DMError as e:
        await trouble(context.bot, e)


async def trouble(bot, e):
    now, day = int(time.time()), datetime.now(config.TZ).strftime("%Y-%m-%d")
    if not direct.num("km_bad"):
        db.kv("km_bad", now)
    if db.kv("km_warn") != day and (e.hard or now - direct.num("km_bad") > 1800):
        db.kv("km_warn", day)
        await posts.tell_owners(bot, T.KM_TROUBLE.format(why=e))


async def poll(bot):
    now, found = int(time.time()), await post_list()
    counts, hot = json.loads(db.kv("km_counts") or "{}"), json.loads(db.kv("km_hot") or "{}")
    for p in found:
        n = p.get("commentCount") or 0
        if counts.get(p["id"]) != n:
            hot[p["id"]] = now + HOT
        counts[p["id"]] = n
    turn = now - direct.num("km_turn") >= 600
    if turn:
        db.kv("km_turn", now)
    todo = [p for i, p in enumerate(found) if hot.get(p["id"], 0) > now or (turn and i < FRESH)][:12]
    ids = {p["id"] for p in found}
    db.kv("km_counts", json.dumps({k: v for k, v in counts.items() if k in ids}))
    db.kv("km_hot", json.dumps({k: v for k, v in hot.items() if v > now}))
    left = AT_ONCE
    for p in todo:
        try:
            tree = await read(p)
        except DMError as e:
            if e.hard or time.time() < direct._wait[0]:
                raise
            hot[p["id"]] = now + HOT  # перечитаємо наступного разу
            db.kv("km_hot", json.dumps(hot))
            continue
        for top, c, thread in fresh(p, tree):
            if left <= 0:
                hot[p["id"]] = now + HOT
                db.kv("km_hot", json.dumps(hot))
                return
            left -= 1
            if await safe(bot, p, top, c, thread):
                direct.remember(f"km_seen:{p['id']}", [c["id"]], 500)


def fresh(post, tree):
    """Нові коментарі людей, від старіших: [(головний коментар, цей коментар, гілка до нього)]"""
    start, seen, out = direct.num("km_from"), set(direct.load(f"km_seen:{post['id']}")), []
    for top in tree:
        thread = sorted([top] + [r for r in top.get("replies") or [] if r.get("id")], key=at)
        for i, c in enumerate(thread):
            if ours(c) or at(c) < start or c["id"] in seen:
                continue
            if any(ours(x) for x in thread[i + 1:]):  # уже відповіли: ми або власниця
                continue
            if c is not top and not any(ours(x) for x in thread[:i]):  # люди говорять між собою
                continue
            out.append((top, c, thread[:i]))
    return sorted(out, key=lambda x: at(x[1]))


async def safe(bot, post, top, c, thread):
    try:
        await handle(bot, post, top, c, thread)
    except DMError as e:
        if e.hard or time.time() < direct._wait[0]:
            raise
        n = _tries[c["id"]] = _tries.get(c["id"], 0) + 1
        if n < TRIES:
            return False
        await tell(bot, post, top, c, why=e)
    except Exception as e:
        log.exception("comment")
        n = _tries[c["id"]] = _tries.get(c["id"], 0) + 1
        if n < TRIES:
            return False
    _tries.pop(c["id"], None)
    return True


# ================== відповідь ==================

async def handle(bot, post, top, c, thread):
    text, uid = (c.get("message") or "").strip(), uid_of(c)
    others = [x for x in re.findall(r"@([\w.]+)", text) if x.lower().rstrip(".") != T.IG_NAME]
    if not text or LINK.search(text) or (others and not (thread and ours(thread[-1]))):
        return  # реклама або людина кличе подругу
    if time.time() - at(c) > LATE or brain.PRIVATE.search(text) or len(text) > 1000:
        return await tell(bot, post, top, c)
    to = "" if c is top else f"@{name_of(c)} "
    if not re.search(r"\w|\+|\?", text):  # самі смайлики
        return await thanks(top, c, uid, to)
    if not brain.left_today(uid) or not today():
        return await tell(bot, post, top, c)
    before = [("agent" if ours(x) else "user", (x.get("message") or "")[:500]) for x in thread][-6:]
    try:
        answer, keys, need, d = await brain.reply_comment(text, before, (post.get("content") or "")[:3000] or T.KM_NO_TEXT)
    except brain.BrainError as e:
        await brain.warn(bot, e)
        return await tell(bot, post, top, c)
    db.say_add(uid, "k_user", text, ai=1)
    db.log_ev(uid, "ai_q", "km")
    if d.get("thanks") and not (need or d.get("order") or d.get("photo")):
        return await thanks(top, c, uid, to)
    if d.get("order") or d.get("photo"):
        return await to_direct(bot, post, top, c, to, d)
    if need or (d.get("answer") and not answer):
        return await tell(bot, post, top, c)
    if not d.get("answer"):
        return
    answer = to + direct.cut(answer, 300)
    await reply(top["id"], answer, key("r", c["id"]))
    db.say_add(uid, "k_agent", answer)


def today():
    """Загальна межа відповідей за добу: щоб вірусний пост не витратив усі кошти."""
    day = datetime.now(config.TZ).strftime("%Y-%m-%d")
    old = json.loads(db.kv("km_day") or '["", 0]')
    n = old[1] + 1 if old[0] == day else 1
    db.kv("km_day", json.dumps([day, n]))
    return n <= T.KM_LIMIT_DAY


async def thanks(top, c, uid, to):
    """Одній людині дякуємо раз на добу."""
    k, now = f"km_thx:{uid}", int(time.time())
    if now - direct.num(k) < 86400:
        return
    await reply(top["id"], to + T.KM_THANKS, key("r", c["id"]))
    db.kv(k, now)


async def to_direct(bot, post, top, c, to, d):
    """Пишемо в Direct і кажемо про це під постом. Не вийшло написати: кличемо власницю, під постом нічого не обіцяємо."""
    text = T.KM_DM_ORDER if d.get("order") and d.get("sized") else T.KM_DM_PHOTO if d.get("photo") and not d.get("order") else T.KM_DM_SIZE
    try:
        await private(c["id"], brain.hello(text))
    except DMError as e:
        if e.hard or str(e) in (T.IG_WHY_ZERNIO, T.IG_WHY_BUSY):
            raise
        return await tell(bot, post, top, c, why=e)
    note = T.KM_NOTE.format(post=(post.get("content") or T.KM_NO_TEXT)[:700], text=(c.get("message") or "")[:500])
    db.kv(f"dm_note:{name_of(c).lower()}", json.dumps([int(time.time()), note]))  # Direct знатиме, про яку піжаму мова
    await reply(top["id"], to + T.KM_IN_DIRECT, key("r", c["id"]))


# ================== власниці ==================

async def tell(bot, post, top, c, why=None):
    nick, ok = name_of(c), False
    link = str(post.get("permalink") or "")
    text = T.KM_QUESTION.format(who=esc(nick), nick=esc(nick), text=esc((c.get("message") or "")[:2500]), post=esc((post.get("content") or T.KM_NO_TEXT)[:80]),
                                link=f"\n<a href=\"{esc(link)}\">{T.KM_OPEN}</a>" if link else "") + (T.DM_NOT_SENT.format(why=why) if why else "")
    for a in config.ADMIN_IDS:
        try:
            m = await posts.say(bot, a, text, posts.kb([[(T.BTN_ANSWER, "ans")]]))
            db.kv(f"q:{m.message_id}", f"k|{top['id']}|{'' if c is top else nick}|{nick}")
            ok = True
        except TelegramError as e:
            log.warning("comment to owner: %s", e)
    if not ok:
        raise RuntimeError("owner unreachable")
    db.log_ev(uid_of(c), "km_q", "km")


async def owner_answer(bot, msg, target):
    """Слова власниці з'являються під коментарем."""
    _, cid, to, _ = target.split("|", 3)
    if not msg.text:
        return await posts.say(bot, msg.chat_id, T.KM_ONLY_TEXT)
    text = (f"@{to} " if to else "") + msg.text
    if len(text) > 2000:
        return await posts.say(bot, msg.chat_id, T.KM_LONG)
    try:
        await reply(cid, text, f"km-own-{msg.chat_id}-{msg.message_id}")
    except DMError as e:
        return await posts.say(bot, msg.chat_id, T.KM_ANSWER_FAIL.format(why=e))
    await posts.say(bot, msg.chat_id, T.KM_ANSWER_OK)


def add_handlers(app):
    app.job_queue.run_repeating(job, interval=EVERY, first=45, job_kwargs={"max_instances": 1, "coalesce": True, "misfire_grace_time": 60})
