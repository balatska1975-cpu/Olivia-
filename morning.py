"""Ранкові привітання в каналі: щодня о T.MORNING_AT, без звуку, картинки й тексти з T.MORNING по черзі.
Напередодні власниця бачить завтрашнє і може замінити, пропустити або поставити все на паузу. Мовчить: виходить само."""
import json
import logging
import os
from datetime import datetime, timedelta

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden, RetryAfter, TelegramError

import config
import db
import posts
import texts as T

log = logging.getLogger("agent.morning")
HERE = os.path.dirname(os.path.abspath(__file__))
LATE = 90  # хвилин: якщо агент не працював довше, сьогодні вже не публікуємо


def is_on():
    return db.kv("m_on") != "0"


def ymd(d):
    return f"{d:%Y-%m-%d}"


def upcoming(now):
    """День найближчого привітання: сьогодні, якщо воно ще попереду, інакше завтра."""
    h, m = T.MORNING_AT
    early = (now.hour, now.minute) < (h, m) and db.kv("m_sent") != ymd(now)
    return now if early else now + timedelta(days=1)


def plan(day, index=None):
    """Яке привітання вийде цього дня. Те саме, що власниця бачила в прев'ю."""
    p = json.loads(db.kv("m_plan") or "{}")
    if index is None and p.get("day") == day:
        return p["i"] % len(T.MORNING)
    i = (int(db.kv("m_next") or 0) if index is None else index) % len(T.MORNING)
    db.kv("m_plan", json.dumps({"day": day, "i": i}))
    return i


def channel():
    return next((r["chat_id"] for r in posts.chats() if r["type"] == "channel"), None)


async def send_card(bot, chat_id, i, silent=False):
    rel, text, button = T.MORNING[i]
    path = os.path.join(HERE, rel)
    key = f"fid:{rel}:{int(os.path.getmtime(path))}"
    fid = db.kv(key)
    markup = InlineKeyboardMarkup([[InlineKeyboardButton(T.BTN_GROUP_SHOP, url=f"https://t.me/{bot.username}?start=morning")]]) if button else None
    f = None if fid else open(path, "rb")
    try:
        m = await bot.send_photo(chat_id, fid or f, caption=text, parse_mode=ParseMode.HTML, reply_markup=markup,
                                 disable_notification=silent)
    finally:
        if f:
            f.close()
    if not fid and m.photo:
        db.kv(key, m.photo[-1].file_id)
    return m


async def preview(bot, uid, now):
    """Показує найближче привітання і кнопки керування."""
    if not is_on():
        return await posts.say(bot, uid, T.M_PAUSED, posts.kb([[(T.BTN_M_ON, "mg:on")]]))
    d = upcoming(now)
    day, name = ymd(d), T.M_TODAY if d.date() == now.date() else T.M_TOMORROW
    if db.kv("m_skip") == day:
        return await posts.say(bot, uid, T.M_SKIPPED.format(day=name), posts.kb([[(T.BTN_M_BACK, f"mg:back:{day}")]]))
    await send_card(bot, uid, plan(day))
    await posts.say(bot, uid, T.M_PREVIEW.format(day=name, time="%d:%02d" % T.MORNING_AT),
                    posts.kb([[(T.BTN_M_NEXT, f"mg:next:{day}"), (T.BTN_M_SKIP, f"mg:skip:{day}")], [(T.BTN_M_PAUSE, "mg:off")]]))


async def on_callback(context, uid, data):
    bot, now = context.bot, datetime.now(config.TZ)
    act, day = (data.split(":") + [""])[1:3]
    if act == "off":
        db.kv("m_on", "0")
    elif act == "on":
        db.kv("m_on", "1")
    elif act in ("next", "skip", "back"):
        if day != ymd(upcoming(now)):
            return await posts.say(bot, uid, T.M_OLD)
        if act == "next":
            plan(day, plan(day) + 1)
        db.kv("m_skip", day if act == "skip" else "")
    await preview(bot, uid, now)


async def job(context):
    """Щопівхвилини: чи не час показати завтрашнє або опублікувати сьогоднішнє."""
    if not is_on() or not config.ADMIN_IDS:
        return
    now = datetime.now(config.TZ)
    today = ymd(now)
    if now.hour >= T.MORNING_SHOW_HOUR and db.kv("m_shown") != today and db.kv("m_skip") != ymd(now + timedelta(days=1)):
        db.kv("m_shown", today)  # ДО показу: після перезапуску другого не буде
        if channel():
            for a in config.ADMIN_IDS:
                try:
                    await preview(context.bot, a, now)
                except TelegramError as e:
                    log.warning("preview %s: %s", a, e)
    minute = now.hour * 60 + now.minute - (T.MORNING_AT[0] * 60 + T.MORNING_AT[1])
    if 0 <= minute < LATE and db.kv("m_sent") != today and db.kv("m_skip") != today:
        await publish(context.bot, today)


async def publish(bot, today):
    i = plan(today)
    db.kv("m_sent", today)  # ДО відправки: двічі на день не вийде за жодних умов
    cid = channel()
    if not cid:
        return await posts.tell_owners(bot, T.M_NO_CHANNEL)
    try:
        need = await posts._need(bot, cid)
        if need:
            return await posts.tell_owners(bot, T.M_FAIL.format(why=need[0].upper() + need[1:]))
        await posts._send(lambda: send_card(bot, channel(), i, silent=True))
    except (BadRequest, Forbidden, RetryAfter) as e:
        return await posts.tell_owners(bot, T.M_FAIL.format(why=posts.why(e)))
    except TelegramError as e:
        log.warning("publish: %s", e)
        db.kv("m_next", i + 1)
        return await posts.tell_owners(bot, T.M_FAIL.format(why=T.M_UNSURE))
    db.kv("m_next", i + 1)


async def on_forward(bot, msg):
    """Пост каналу сам закріплюється в групі. Привітання відкріплюємо, щоб угорі лишався пост із піжамою."""
    if (msg.caption or "") not in {posts.plain(t) for _, t, _ in T.MORNING}:
        return
    try:
        await bot.unpin_chat_message(msg.chat_id, msg.message_id)
    except TelegramError as e:
        log.info("unpin: %s", e)
        if db.kv("m_pin_told") != "1":
            db.kv("m_pin_told", "1")
            await posts.tell_owners(bot, T.M_PIN)


def add_handlers(app):
    app.job_queue.run_repeating(job, interval=30, first=20)
