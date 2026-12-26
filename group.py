"""Питання в групі: агент відповідає сам через Claude (brain.py) з кнопкою моделі. Чого не знає, замовлення, телефони й фото
передає власниці, її відповідь з'являється в групі. Якщо Claude недоступний, дякує і передає питання, як до версії 1.11.
Працює лише в групах, які власниця підключила (/grupy). На звичайні розмови агент мовчить."""
import asyncio
import logging
import re
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import MessageHandler, filters

import brain
import config
import db
import morning
import posts
import texts as T

log = logging.getLogger("agent.group")
esc = posts.esc
_talks = {}  # повідомлення однієї людини обробляємо по черзі
ASKS = re.compile(r"(?<!\w)(?:цін(?:а|и|у|і|ою|ка)|цен[аыу]|вартіст\w*|коштує\w*|коштують|стоїть|скільки|сколько|стоит|поч[іо]м|"
                  r"розмір\w*|размер\w*|тканин\w*|ткань|матеріал\w*|склад|наявн\w*|налич\w*|замов\w*|заказ\w*|доставк\w*|"
                  r"оплат\w*|відправ\w*|накладен\w*)(?!\w)", re.I)
BUYS = re.compile(r"(?<!\w)(?:хочу|беру|візьму|куплю)(?!\w)|^\s*\+\s*$", re.I)  # тільки під постом магазину


def is_question(msg, bot_id):
    text = msg.text or msg.caption or ""
    to = msg.reply_to_message
    if to and to.from_user and to.from_user.id == bot_id and not to.is_automatic_forward:
        return True  # людина відповіла самому агентові
    kinds = {e.type for e in (msg.entities or msg.caption_entities or ())}
    if len(text) > 300 or kinds & {"url", "text_link", "mention"}:
        return False  # схоже на рекламу чи спам: не дякуємо
    return bool(ASKS.search(text) or (to and to.is_automatic_forward and BUYS.search(text)))


async def on_group(update, context):
    msg, u = update.effective_message, update.effective_user
    if msg and msg.is_automatic_forward and posts.chat_row(msg.chat_id):
        return await morning.on_forward(context.bot, msg)
    if not msg or not u or u.is_bot or msg.sender_chat or msg.is_automatic_forward or config.is_admin(u.id):
        return
    if not posts.chat_row(msg.chat_id) or not is_question(msg, context.bot.id):
        return
    context.application.create_task(respond(context.bot, msg, u), update=update)  # окремо: інші не чекають, поки Claude думає


def url(bot, key):
    return f"https://t.me/{bot.username}?start={key}"


async def respond(bot, msg, u):
    async with _talks.setdefault(u.id, asyncio.Lock()):
        to = msg.reply_to_message
        said = (to.text or to.caption or "") if to else ""
        mine = bool(to and to.from_user and to.from_user.id == bot.id and not to.is_automatic_forward)
        to_olga = mine and (not said or said.startswith(T.ANSWER_HEAD_PLAIN.format(owner=T.OWNER_ROD)))  # відповідають на слова самої Ольги
        if not msg.text or to_olga or brain.PRIVATE.search(msg.text) or not brain.left_today(u.id):
            return await thanks(bot, msg, u)
        before = [({"g_user": "user", "g_agent": "agent"}[r], t) for r, t in db.talk(u.id, ("g_user", "g_agent"), n=6)]
        db.say_add(u.id, "g_user", msg.text, ai=1)
        try:
            text, keys, call, d = await brain.reply_group(msg.text, before, post=(said[:2000] or T.GROUP_POST_PHOTO) if to and to.is_automatic_forward else "",
                                                          quoted=said[:1000] if mine else "")
        except brain.BrainError as e:
            await brain.warn(bot, e)
            return await thanks(bot, msg, u)
        if not d.get("answer", True) and not d.get("to_owner") and not d.get("order"):
            return  # звичайна розмова між людьми, не про магазин
        db.log_ev(u.id, "ai_q", "group")
        text, order = text or T.AI_UNSURE, bool(d.get("order"))
        if call or order:
            if not await to_owner(bot, msg, u):
                return  # не обіцяємо відповіді, якщо власниця питання не отримала
            db.log_ev(u.id, "group_q")
            text = brain.with_passed(text, T.GROUP_PASSED, T.GROUP_PASSED_SHORT)
        db.say_add(u.id, "g_agent", text)
        rows = [[InlineKeyboardButton(T.PRODUCTS[k][0], url=url(bot, k))] for k in keys]
        if order:
            rows.append([InlineKeyboardButton(T.BTN_GROUP_ORDER, url=url(bot, "ask"))])
        elif not rows:
            rows.append([InlineKeyboardButton(T.BTN_GROUP_SHOP, url=url(bot, "group"))])
        try:
            await msg.reply_text(text, do_quote=True, reply_markup=InlineKeyboardMarkup(rows), disable_web_page_preview=True)
        except TelegramError as e:
            log.warning("group answer: %s", e)


async def thanks(bot, msg, u):
    """Без Claude: передаємо власниці й дякуємо (одній людині раз на 10 хвилин)."""
    if not await to_owner(bot, msg, u):
        return  # не обіцяємо відповіді, якщо власниця питання не отримала
    db.log_ev(u.id, "group_q")
    key, now = f"gthanks:{msg.chat_id}:{u.id}", int(time.time())
    if now - int(db.kv(key) or 0) < 600:
        return
    db.kv(key, now)
    try:
        await msg.reply_text(T.GROUP_THANKS.format(name=T.OWNER_NAME), do_quote=True,
                             reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(T.BTN_GROUP_SHOP, url=url(bot, "group"))]]))
    except TelegramError as e:
        log.warning("group thanks: %s", e)


async def to_owner(bot, msg, u):
    to = msg.reply_to_message
    words = posts.plain(to.text_html or to.caption_html or "")[:60] if to and to.is_automatic_forward else ""
    who = esc(u.full_name) + (f" (@{u.username})" if u.username else "")
    text = T.GROUP_QUESTION.format(title=esc(msg.chat.title), who=who, under=T.GROUP_UNDER.format(post=esc(words)) if words else "",
                                   text=esc((msg.text or msg.caption or T.FILE_BELOW)[:3000]),
                                   link=T.GROUP_LINK.format(url=msg.link) if msg.link else "")
    target = f"g|{msg.chat_id}|{msg.message_id}|{u.full_name}"
    ok = False
    for a in config.ADMIN_IDS:
        try:
            m = await posts.say(bot, a, text, posts.kb([[(T.BTN_ANSWER, "ans")]]))
            db.kv(f"q:{m.message_id}", target)
            ok = True
            if not msg.text:
                m2 = await bot.copy_message(a, msg.chat_id, msg.message_id)
                db.kv(f"q:{m2.message_id}", target)
        except TelegramError as e:
            log.warning("group to owner: %s", e)
    return ok


def add_handlers(app):
    app.add_handler(MessageHandler(filters.ChatType.GROUPS & filters.UpdateType.MESSAGE & ~filters.COMMAND
                                   & ~filters.StatusUpdate.ALL, on_group))
