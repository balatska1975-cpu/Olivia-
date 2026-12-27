"""Асистент в особистих повідомленнях власниці (Telegram Business → Чат-боти). Відповідає через Claude (brain.py) з її акаунта.
Правила: лише про магазин; якщо власниця сама писала в чаті, мовчить T.BIZ_QUIET годин; замовлення й складне передає їй.
Працює тільки для акаунта власниці (ADMIN_ID): чуже підключення агента до свого Telegram ігнорується."""
import asyncio
import json
import logging
import time
from datetime import datetime

from telegram import BusinessConnection, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest, TelegramError
from telegram.ext import BusinessConnectionHandler, MessageHandler, filters

import brain
import config
import db
import posts
import texts as T

log = logging.getLogger("agent.assistant")
esc = posts.esc
SERVICE = {777000, 42777}  # службові чати Telegram: там коди для входу, їх не читаємо й нікуди не передаємо
ROLES = {"b_user": "user", "b_agent": "agent", "b_owner": "owner"}
_talks = {}


# Новіший Telegram може прислати підключення без поля can_reply, а бібліотека 21.6 його вимагає
def _patch():
    old = BusinessConnection.de_json.__func__

    def de_json(cls, data, bot=None):
        if data and "can_reply" not in data:
            data = {**data, "can_reply": bool((data.get("rights") or {}).get("can_reply"))}
        return old(cls, data, bot)
    BusinessConnection.de_json = classmethod(de_json)


_patch()


# ================== увімкнення і підключення ==================

def is_on():
    return db.kv("as_on") == "1"


def save(c):
    d = {"user": c.user.id, "on": bool(c.is_enabled), "reply": bool(c.can_reply)}
    db.kv(f"as_conn:{c.id}", json.dumps(d))
    return d


async def connection(bot, cid):
    d = json.loads(db.kv(f"as_conn:{cid}") or "null")
    return d or save(await bot.get_business_connection(cid))


async def on_connection(update, context):
    c = update.business_connection
    if not config.is_admin(c.user.id):
        return log.warning("чуже підключення: ігноруємо")
    save(c)
    if not c.is_enabled:
        db.kv("as_ready", "")
        return await posts.say(context.bot, c.user.id, T.BIZ_OFF_LINE)
    db.kv("as_ready", "1")
    await posts.say(context.bot, c.user.id, (T.BIZ_CONNECTED if c.can_reply else T.BIZ_NO_RIGHT) + "\n\n" + (T.BIZ_IS_ON if is_on() else T.BIZ_IS_OFF))


async def cmd(update, context):
    arg = (context.args[0] if context.args else "").lower().strip(" .,!?«»\"'")  # «on.» теж вмикає
    await switch(context.bot, update.effective_user.id, {"on": "on", "off": "off", "вкл": "on", "увімкни": "on", "викл": "off", "вимкни": "off"}.get(arg, ""))


async def switch(bot, uid, act):
    if act:
        db.kv("as_on", "1" if act == "on" else "")
    on = is_on()
    text = T.BIZ_IS_ON if on else T.BIZ_IS_OFF
    if on and db.kv("as_ready") != "1":
        text += "\n\n" + T.BIZ_NOT_SEEN
    await posts.say(bot, uid, text, posts.kb([[(T.BTN_BIZ_OFF, "as:off") if on else (T.BTN_BIZ_ON, "as:on")]]))


# ================== повідомлення в особистих ==================

async def on_business(update, context):
    msg = update.business_message
    if not msg or msg.chat.type != "private" or msg.chat.id in SERVICE or msg.sender_business_bot:
        return
    try:
        conn = await connection(context.bot, msg.business_connection_id)
    except TelegramError as e:
        return log.warning("connection: %s", e)
    if not config.is_admin(conn["user"]) or not conn["on"]:
        return
    db.kv("as_ready", "1")
    who, chat = msg.from_user, msg.chat.id
    if who and who.id == conn["user"]:  # пише сама власниця: далі мовчимо
        if not msg.is_from_offline:  # автопривітання й заплановані повідомлення не рахуються
            db.kv(f"as_own:{chat}", int(time.time()))
            if msg.text and db.talk(chat, ("b_agent",), n=1):
                db.say_add(chat, "b_owner", msg.text[:brain.MAX_TEXT])
        return
    if not is_on() or not who or who.is_bot or chat == conn["user"] or quiet(chat):
        return
    context.application.create_task(respond(context.bot, msg, conn["user"]), update=update)


def quiet(chat):
    return time.time() - int(db.kv(f"as_own:{chat}") or 0) < T.BIZ_QUIET * 3600


def kind_of(msg):
    for k, name in T.BIZ_FILES.items():
        if getattr(msg, k, None):
            return name
    return ""


async def respond(bot, msg, owner):
    chat = msg.chat.id
    async with _talks.setdefault(chat, asyncio.Lock()):
        if quiet(chat) or not is_on():
            return
        file = kind_of(msg)
        words = msg.text or msg.caption or ""
        if not msg.text and not file:
            return  # стікер, реакція тощо
        text, keys, call, d = "", [], True, {}
        if msg.text and len(words) <= brain.MAX_TEXT and not brain.PRIVATE.search(words) and brain.left_today(chat):
            before = [(ROLES[r], t) for r, t in db.talk(chat, tuple(ROLES))]
            try:
                text, keys, call, d = await brain.reply_live(words, before, T.BRAIN_BUSINESS)
            except brain.BrainError as e:  # людина збою не бачить, повідомлення є в чаті власниці
                await brain.warn(bot, e)
                await tell(bot, owner, msg, words)
                return
            if brain.quiet(d):
                db.say_add(chat, "b_skip", "", ai=1)  # не про магазин: мовчимо і текст не зберігаємо
                return
            db.say_add(chat, "b_user", words, ai=1)
            db.log_ev(chat, "ai_q", "biz")
            if brain.liked(d):  # сердечко від вашого імені Telegram не дозволяє: просто мовчимо
                return
        else:
            db.say_add(chat, "b_user", (f"({file}) " if file else "") + words[:brain.MAX_TEXT])
        if quiet(chat):  # поки Claude думав, власниця відповіла сама
            return
        if call:
            if not await tell(bot, owner, msg, (f"({file}) " if file else "") + words):
                return
            db.log_ev(chat, "biz_q")
            now, key = int(time.time()), f"as_said:{chat}"
            if not text and now - int(db.kv(key) or 0) < 600:  # кілька фото поспіль: кажемо один раз
                return await copy(bot, owner, msg)
            db.kv(key, now)
            text = brain.hold(text, d)
        if brain.HELLO.match(words) or not db.talk(chat, ("b_agent", "b_owner"), n=1):
            text = brain.hello(text)
        if await answer(bot, msg, owner, text, keys):
            db.say_add(chat, "b_agent", text)
        await copy(bot, owner, msg)


async def answer(bot, msg, owner, text, keys):
    def url(k):
        return f"https://t.me/{bot.username}?start={k}"
    k = dict(business_connection_id=msg.business_connection_id, disable_web_page_preview=True)
    rows = [[InlineKeyboardButton(T.PRODUCTS[x][0], url=url(x))] for x in keys]
    try:
        try:
            await bot.send_message(msg.chat.id, text, reply_markup=InlineKeyboardMarkup(rows) if rows else None, **k)
        except BadRequest:
            if not rows:
                raise
            links = "\n".join(f"{T.PRODUCTS[x][0]}: {url(x)}" for x in keys)  # кнопки не дозволено: даємо посиланням
            await bot.send_message(msg.chat.id, text + "\n\n" + links, **k)
        return True
    except TelegramError as e:
        log.warning("business answer: %s", e)
        day = datetime.now(config.TZ).strftime("%Y-%m-%d")
        if db.kv("as_warn") != day:
            db.kv("as_warn", day)
            await posts.tell_owners(bot, T.BIZ_CANT.format(err=esc(e)))
        return False


# ================== власниці ==================

def person(chat):
    """Ім'я людини з посиланням на чат із нею."""
    url = f"https://t.me/{chat.username}" if chat.username else f"tg://user?id={chat.id}"
    return f"<a href=\"{url}\">{esc(chat.full_name or chat.username or chat.id)}</a>" + (f" (@{esc(chat.username)})" if chat.username else "")


async def tell(bot, owner, msg, words):
    try:
        await posts.say(bot, owner, T.BIZ_QUESTION.format(who=person(msg.chat), text=esc(words[:3000])))
        return True
    except TelegramError as e:
        log.warning("business to owner: %s", e)
        return False


async def copy(bot, owner, msg):
    """Одна розмова за день = одне повідомлення без звуку, яке доповнюється."""
    chat, today = msg.chat.id, datetime.now(config.TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    with db.conn() as c:
        rows = c.execute("SELECT role, text FROM dialog WHERE user_id=? AND at>=? AND role IN ('b_user','b_agent','b_owner') ORDER BY id",
                         (chat, int(today.timestamp()))).fetchall()
    lines, size = [], 0
    for role, text in reversed([tuple(r) for r in rows]):
        line = f"<b>{T.BIZ_WHO[role]}:</b> {esc(text[:700])}"
        size += len(text[:700]) + 12
        if size > 3500:
            lines.append("…")
            break
        lines.append(line)
    text = T.BIZ_COPY.format(who=person(msg.chat), date=f"{today:%d.%m}", rows="\n\n".join(reversed(lines)))
    old = json.loads(db.kv(f"as_copy:{chat}") or "{}")
    try:
        if old.get("day") == f"{today:%Y-%m-%d}":
            try:
                return await bot.edit_message_text(text, chat_id=owner, message_id=old["mid"], parse_mode=posts.HTML, disable_web_page_preview=True)
            except BadRequest as e:
                if "not modified" in str(e).lower():
                    return
        m = await bot.send_message(owner, text, parse_mode=posts.HTML, disable_web_page_preview=True, disable_notification=True)
        db.kv(f"as_copy:{chat}", json.dumps({"day": f"{today:%Y-%m-%d}", "mid": m.message_id}))
    except TelegramError as e:
        log.warning("business copy: %s", e)


def add_handlers(app):
    """Першими: звичайні обробники особистих повідомлень агента не мають чіпати чатів власниці."""
    app.add_handler(BusinessConnectionHandler(on_connection))
    app.add_handler(MessageHandler(filters.UpdateType.BUSINESS_MESSAGES, on_business))
