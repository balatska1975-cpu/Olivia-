"""Кістяк AI-агента в Telegram: меню, про мене, продукти, кабінет, питання власниці, розсилки, фото, подарунок,
підписка на канал (за бажанням), звіт власниці о 9:00, «Агента оновлено».
Пости в групи й канал за словом власниці: posts.py і ai.py. Відповіді людям і завдання власниці через Claude: brain.py. Питання в групі: group.py. Ранкові привітання: morning.py.
Асистент в особистих власниці: assistant.py. Публікація в Instagram через Zernio: instagram.py. Відповіді в Direct: direct.py. Коментарі під постами: comments.py.
Команди, меню, /admin і /stats: commands.py (список у T.COMMANDS). Копія бази: backup.py. Клієнти: crm.py, старі розмови: oldchats.py.
Запуск: python bot.py. Тексти в texts.py, налаштування в config.py, база в db.py.
Додаток продажів (launch.py + wfp.py + texts_launch.py) підключається сам, якщо ці файли є в папці."""
import asyncio
import html
import logging
import os
import re
import time
from collections import Counter
from datetime import datetime, timedelta
from urllib.parse import quote

from telegram import (InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto,
                      ReplyKeyboardMarkup, ReplyParameters, Update)
from telegram.constants import ChatAction, ParseMode
from telegram.error import BadRequest, Forbidden, NetworkError
from telegram.ext import (Application, ApplicationBuilder, CallbackQueryHandler, ContextTypes,
                          MessageHandler, filters)

import adctl
import adpeople
import adpost
import adstat
import assistant
import backup
import brain
import commands
import comments
import config
import crm
import db
import direct
import group
import instagram
import konektor
import morning
import oldchats
import planer
import posts
import promo
import reklama
import texts as T

# Додаток продажів: якщо в папці є launch.py, агент уміє запуски й оплату. Помилки в ньому не ховаємо.
if os.path.exists(os.path.join(os.path.dirname(os.path.abspath(__file__)), "launch.py")):
    import launch
else:
    launch = None

logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("agent")
HTML = ParseMode.HTML
HERE = os.path.dirname(os.path.abspath(__file__))


# ================== клавіатури ==================

def main_button():
    return T.BTN_LAUNCH if launch else T.BTN_ORDER


def menu_buttons():
    b = [main_button(), T.BTN_ORDER, T.BTN_PRODUCTS, T.BTN_THERMO, T.BTN_HELP, T.BTN_MAIN, T.BTN_CONTACTS, T.BTN_SHARE, T.BTN_ADMIN,
         T.BTN_MAIN_OLD, T.BTN_ASK_OLD, T.BTN_CABINET]  # останні три: зі старих меню
    return set(b)


def kb_bottom(uid):
    """Нижнє меню: широка головна кнопка зверху, далі по 2 в ряд. Власниці ще «Керування»."""
    rows = [[main_button()], [T.BTN_PRODUCTS, T.BTN_THERMO], [T.BTN_HELP, T.BTN_MAIN], [T.BTN_CONTACTS, T.BTN_SHARE]]
    if config.is_admin(uid):
        rows.append([T.BTN_ADMIN])
    return ReplyKeyboardMarkup(rows, resize_keyboard=True, one_time_keyboard=True)  # ховається після натискання: інакше закриває фото


def kb(rows):
    """rows: [[("Текст", "callback або https://посилання"), ...], ...]"""
    return InlineKeyboardMarkup([[InlineKeyboardButton(t, url=d) if d.startswith("http") else
                                  InlineKeyboardButton(t, callback_data=d) for t, d in r] for r in rows if r])


def kb_nav(back=None):
    row = [(T.BTN_BACK, back)] if back else []
    return kb([row + [(T.BTN_HOME, "home")]])


def esc(s):
    return html.escape(str(s or ""))


def who(u):
    name = esc(u.full_name if hasattr(u, "full_name") else u.get("name"))
    nick = u.username if hasattr(u, "username") else u.get("username")
    return f"{name} (@{nick})" if nick else name


# ================== стан людини (зберігається в базі, не губиться після оновлення) ==================

def state(uid, value=None):
    if value is None:
        return db.kv(f"st:{uid}") or ""
    return db.kv(f"st:{uid}", value)


# ================== надсилання з фото / відео ==================

def media_path(rel):
    p = os.path.join(HERE, rel or "")
    return p if rel and os.path.isfile(p) else ""


async def send(bot, chat_id, text, markup=None, media=""):
    """Текст, а якщо є файл у images/, то фото чи відео з текстом. Telegram дає під фото до 1024 знаків:
    довший текст іде окремим повідомленням після фото. file_id запам'ятовуємо, щоб не вантажити файл щоразу."""
    path = media_path(media)
    if path:
        fid_key = f"fid:{media}:{int(os.path.getmtime(path))}"
        fid = db.kv(fid_key)
        short = len(text) <= 1000
        is_video = path.lower().endswith((".mp4", ".mov"))
        try:
            src = fid or open(path, "rb")
            k = dict(caption=text if short else None, parse_mode=HTML, reply_markup=markup if short else None)
            m = await (bot.send_video(chat_id, src, **k) if is_video else bot.send_photo(chat_id, src, **k))
            if not fid:
                got = m.video.file_id if is_video and m.video else (m.photo[-1].file_id if m.photo else "")
                if got:
                    db.kv(fid_key, got)
            if short:
                return m
        except Exception as e:
            log.warning("media %s: %s", media, e)
    return await bot.send_message(chat_id, text, parse_mode=HTML, reply_markup=markup, disable_web_page_preview=True)


async def send_album(bot, chat_id, rels):
    """Кілька фото одним альбомом (2-10 штук). file_id запам'ятовуємо, як у send(). True, якщо вдалося."""
    items, files, keys = [], [], []
    for rel in rels:
        path = media_path(rel)
        if not path:
            continue
        key = f"fid:{rel}:{int(os.path.getmtime(path))}"
        fid = db.kv(key)
        if not fid:
            f = open(path, "rb")
            files.append(f)
        items.append(InputMediaPhoto(fid or f))
        keys.append((key, fid))
    try:
        if len(items) < 2:
            return False
        msgs = await bot.send_media_group(chat_id, items)
        for (key, fid), m in zip(keys, msgs):
            if not fid and m.photo:
                db.kv(key, m.photo[-1].file_id)
        return True
    except Exception as e:
        log.warning("album %s: %s", rels, e)
        return False
    finally:
        for f in files:
            f.close()


# ================== власниці ==================

async def notify_admins(bot, text, **k):
    """Повертає, скільком власницям дійшло."""
    ok = 0
    for a in config.ADMIN_IDS:
        try:
            await bot.send_message(a, text, parse_mode=HTML, disable_web_page_preview=True, **k)
            ok += 1
        except Exception as e:
            log.warning("admin notify %s: %s", a, e)
    return ok


src_name = commands.src_name


def topic_name(topic):
    if topic.startswith("order:"):  # «Замовити цю» під фото в каруселі
        return f"{T.TOPICS['order']}, {topic_name(topic[6:])}"
    title = launch.topic_title(topic) if launch else ""
    if title or topic in T.PRODUCTS:
        return title or T.PRODUCTS[topic][0]
    return T.TOPICS.get(topic) or T.TOPIC_GONE.format(key=topic)


def before_text(uid, before=None):
    """Кілька попередніх повідомлень розмови, щоб власниця бачила, про що йшлося."""
    names = {"user": "Людина", "agent": "Агент", "owner": "Ви"}
    rows = [f"<b>{names[r]}:</b> {esc(t[:200] + ('…' if len(t) > 200 else ''))}"
            for r, t in db.talk(uid, ("user", "agent", "owner"), n=4, before=before)]
    return T.ADMIN_BEFORE.format(rows="\n".join(rows)) if rows else ""


async def to_owner(context, msg, u, head, topic="", thank=False):
    """Передає повідомлення людини власниці. Відповідь через «Відповісти» повернеться цій людині.
    Альбом приходить частинами: заголовок і «Дякую» тільки до першої. thank=True дякує завжди, інакше раз на 2 хвилини.
    Повертає (чи дійшло власниці, чи це продовження альбому)."""
    bot, text = context.bot, msg.text or ""
    if len(text) > 3000:  # дуже довге не вміститься під заголовок: пересилаємо цілим нижче
        text = ""
    more = bool(msg.media_group_id) and db.kv(f"album:{u.id}") == msg.media_group_id
    if msg.media_group_id:
        db.kv(f"album:{u.id}", msg.media_group_id)
    ok = False
    head = head.format(who=who(u), uid=u.id, text=esc(text or msg.caption or T.FILE_BELOW), before=before_text(u.id))
    if topic:
        head = f"Тема: <b>{esc(topic_name(topic))}</b>\n" + head
    for a in config.ADMIN_IDS:
        try:
            if not more:
                m = await bot.send_message(a, head, parse_mode=HTML, reply_markup=kb([[(T.BTN_ANSWER, "ans")], [(T.BTN_CARD, "cl:q")]]))
                db.kv(f"q:{m.message_id}", u.id)
                ok = ok or bool(text)
            if not text:
                m2 = await bot.copy_message(a, msg.chat_id, msg.message_id)
                db.kv(f"q:{m2.message_id}", u.id)
                ok = True
        except Exception as e:
            log.warning("to owner: %s", e)
    now = int(time.time())
    if not more:
        db.say_add(u.id, "user", (msg.text or msg.caption or T.FILE_BELOW)[:brain.MAX_TEXT], passed=int(ok))
    if not ok:
        await msg.reply_text(T.ERROR_USER)
    elif not more and (thank or now - int(db.kv(f"thanks:{u.id}") or 0) > 120):
        db.kv(f"thanks:{u.id}", now)  # на кілька повідомлень поспіль дякуємо один раз
        await msg.reply_text(T.ASK_SENT, reply_markup=kb_bottom(u.id))
    return ok, more


# ================== відповіді людям через Claude (brain.py) ==================

_talks = {}  # повідомлення однієї людини обробляємо по черзі


async def with_typing(bot, chat_id, work):
    """Поки Claude думає, людина бачить «друкує…»."""
    async def typing():
        while True:
            try:
                await bot.send_chat_action(chat_id, ChatAction.TYPING)
            except Exception:
                pass
            await asyncio.sleep(4)
    t = asyncio.create_task(typing())
    try:
        return await work
    finally:
        t.cancel()


async def pass_to_owner(bot, u, rid):
    """Передає власниці збережене повідомлення людини. True, якщо дійшло (або вже було передано)."""
    row = db.say_get(rid)
    if not db.say_passed(rid):
        return True
    text, ok = T.ADMIN_QUESTION.format(who=who(u), uid=u.id, text=esc(row["text"]), before=before_text(u.id, rid)), False
    for a in config.ADMIN_IDS:
        try:
            m = await bot.send_message(a, text, parse_mode=HTML, disable_web_page_preview=True, reply_markup=kb([[(T.BTN_ANSWER, "ans")], [(T.BTN_CARD, "cl:q")]]))
            db.kv(f"q:{m.message_id}", u.id)
            ok = True
        except Exception as e:
            log.warning("pass: %s", e)
    if ok:
        db.log_ev(u.id, "question")
    else:
        with db.conn() as c:
            c.execute("UPDATE dialog SET passed=0 WHERE id=?", (rid,))
    return ok


def for_ai(uid, msg):
    """Чи може це повідомлення взяти Claude. Файли, телефони, картки, довге, понад ліміт і відповідь Ользі йдуть власниці."""
    if not msg.text or len(msg.text) > brain.MAX_TEXT or brain.PRIVATE.search(msg.text):
        return False
    last = db.talk(uid, ("user", "agent", "owner"), n=1)
    if last and last[0][0] == "owner":  # Ольга щойно відповіла: людина пише саме їй
        return False
    return brain.left_today(uid)


async def talk(context, msg, u):
    async with _talks.setdefault(u.id, asyncio.Lock()):
        if not for_ai(u.id, msg):
            ok, more = await to_owner(context, msg, u, T.ADMIN_MESSAGE)
            if ok and not more:
                db.log_ev(u.id, "message")
            return
        bot, before = context.bot, db.talk(u.id, ("user", "agent", "owner"))
        try:
            rid = db.say_add(u.id, "user", msg.text, ai=1)
            db.log_ev(u.id, "ai_q")
            text, keys, call = await with_typing(bot, msg.chat_id, brain.reply(msg.text, before))
        except brain.BrainError as e:  # людина збою не бачить: повідомлення йде власниці
            await brain.warn(bot, e)
            await msg.reply_text(T.ASK_SENT if await pass_to_owner(bot, u, rid) else T.ERROR_USER, reply_markup=kb_bottom(u.id))
            return
        text = text or T.AI_UNSURE
        if call:
            done = await pass_to_owner(bot, u, rid)
            if keys and crm.BUYS.search(msg.text) and "?" not in msg.text:
                crm.order(f"t:{u.id}", u.full_name, u.username or "", crm.tg_src(u.id), {keys[0]: ""} if len(keys) == 1 else {}, msg.text)
            text = brain.with_passed(text, T.AI_PASSED, T.AI_PASSED_SHORT) if done else text + "\n\n" + T.ERROR_USER
        db.say_add(u.id, "agent", text)
        rows = [[(T.PRODUCTS[k][0], f"prod:{k}")] for k in keys]
        rows.append(([] if call else [(T.BTN_PASS, f"ai:pass:{rid}")]) + [(T.BTN_HOME, "home")])
        await msg.reply_text(text, reply_markup=kb(rows), disable_web_page_preview=True)


async def pass_button(bot, u, chat_id, rid):
    row = db.say_get(rid)
    if not row or row["user_id"] != u.id or row["role"] != "user":
        text = T.AI_PASS_GONE
    elif row["passed"]:
        text = T.AI_PASS_ALREADY
    else:
        text = T.AI_PASSED if await pass_to_owner(bot, u, rid) else T.ERROR_USER
    await bot.send_message(chat_id, text, reply_markup=kb_bottom(u.id))


# ================== завдання власниці через Claude ==================

async def do_task(bot, uid, text):
    async with _talks.setdefault(uid, asyncio.Lock()):
        before = db.talk(uid, ("task", "result"), n=6, hours=12)
        await bot.send_message(uid, T.TASK_WAIT)
        try:
            d = await with_typing(bot, uid, brain.task(text, before))
        except brain.BrainError as e:
            await bot.send_message(uid, T.TASK_FAIL.format(why=e))
            return
        db.say_add(uid, "task", text)
        rid = db.say_add(uid, "result", d["text"])
        markup = kb([[(T.BTN_TASK_POST, f"ai:post:{rid}")]]) if d["kind"] == "post" else None
        if posts.size(d["text"]) <= 4096:
            await bot.send_message(uid, d["text"], parse_mode=HTML, reply_markup=markup, disable_web_page_preview=True)
        else:
            full = posts.plain(d["text"])
            for i in range(0, len(full), 3500):
                await bot.send_message(uid, full[i:i + 3500], disable_web_page_preview=True)
        await bot.send_message(uid, (d["note"][:3000] + "\n\n" if d["note"] else "") + T.TASK_NOTE, parse_mode=HTML)


async def post_button(bot, uid, rid):
    row = db.say_get(rid)
    if not row or row["user_id"] != uid or row["role"] != "result":
        await bot.send_message(uid, T.P_OLD)
        return
    await posts.new_with_text(bot, uid, row["text"])


# ================== підписка на канал (за бажанням) ==================

async def gate_ok(bot, chat_id, uid, src=None, is_new=False):
    """True, якщо можна далі. Якщо канал не задано, людина вже підписана або агент не може перевірити, пропускаємо."""
    if not T.CHANNEL or config.is_admin(uid) or db.kv(f"gate:{uid}") == "1":
        return True
    try:
        m = await bot.get_chat_member(T.CHANNEL, uid)
        if m.status in ("member", "administrator", "creator", "restricted"):
            db.kv(f"gate:{uid}", "1")
            db.log_ev(uid, "gate_ok")
            return True
    except Exception as e:
        log.warning("gate %s: %s", T.CHANNEL, e)
        day = datetime.now(config.TZ).strftime("%Y-%m-%d")
        if db.kv("gate_warn") != day:  # власниці раз на добу
            db.kv("gate_warn", day)
            await notify_admins(bot, T.ADMIN_GATE_WARN.format(channel=esc(T.CHANNEL)))
        return True
    if src is not None:  # запам'ятати, куди людина йшла, щоб продовжити після підписки
        db.kv(f"gate_src:{uid}", src)
        db.kv(f"gate_new:{uid}", "1" if is_new else "")
    url = "https://t.me/" + T.CHANNEL.lstrip("@")
    await bot.send_message(chat_id, T.GATE, parse_mode=HTML,
                           reply_markup=kb([[(T.BTN_GATE_SUB, url)], [(T.BTN_GATE_CHECK, "gate")]]))
    return False


# ================== старт і меню ==================

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u = update.effective_user
    chat_id = update.effective_chat.id
    src = (context.args[0] if context.args else "")[:40]
    is_new = db.touch_user(u.id, u.full_name, u.username or "", src)
    state(u.id, "")
    db.log_ev(u.id, "start", src)
    if is_new:
        await send(context.bot, chat_id, promo.line(T.WELCOME.format(name=esc(u.first_name), owner=T.OWNER_ROD)),
                   kb_bottom(u.id), T.PHOTOS.get("welcome"))
        total, _, _ = db.stats()
        if not config.is_admin(u.id):
            await notify_admins(context.bot, T.ADMIN_NEW_USER.format(who=who(u), src=esc(src_name(src)), total=total))
    else:
        await update.message.reply_text(promo.line(T.WELCOME_BACK.format(name=esc(u.first_name))), parse_mode=HTML,
                                        reply_markup=kb_bottom(u.id))
    if not await gate_ok(context.bot, chat_id, u.id, src, is_new):
        return
    await after_start(context, chat_id, u.id, src, is_new)


async def after_start(context, chat_id, uid, src, is_new):
    """Що робити після старту (і після підписки на канал): подарунок новим і розділ за міткою ?start=..."""
    if (is_new or src == "gift") and T.GIFT_FILE:
        await send_gift(context.bot, chat_id, uid)
    # Мітка ?start=... може одразу відкривати розділ: ?start=p1 → продукт p1, ?start=ask → питання, ?start=about
    if launch and await launch.on_start(context, chat_id, uid, src):
        pass  # продажі: картка запуску, воронка-магніт або тест за міткою
    elif src in T.PRODUCTS:
        await show_product(chat_id, context, src)
    elif src in T.SOLD:  # старе посилання на продану модель
        await context.bot.send_message(chat_id, T.PRODUCT_GONE)
        await show_products(chat_id, context, uid=uid)
    elif src in ("group", "morning"):  # кнопка «Подивитися піжами» обіцяє саме піжами
        await show_products(chat_id, context, uid=uid)
    elif src == "ask":
        await ask_start(chat_id, context, uid)
    elif src == "about":
        await show_about(chat_id, context, uid)


async def send_gift(bot, chat_id, uid):
    path = media_path(T.GIFT_FILE)
    if not path:
        return
    fid_key = f"fid:{T.GIFT_FILE}:{int(os.path.getmtime(path))}"
    fid = db.kv(fid_key)
    try:
        m = await bot.send_document(chat_id, fid or open(path, "rb"), caption=T.GIFT_TEXT, parse_mode=HTML)
        if not fid and m.document:
            db.kv(fid_key, m.document.file_id)
        db.log_ev(uid, "gift")
    except Exception as e:
        log.warning("gift: %s", e)


async def menu_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    state(update.effective_user.id, "")
    await update.message.reply_text(T.MENU_HINT, reply_markup=kb_bottom(update.effective_user.id))


async def myid(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(f"Ваш Telegram ID: <code>{update.effective_user.id}</code>", parse_mode=HTML)


async def contact_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid, chat_id = update.effective_user.id, update.effective_chat.id
    if await gate_ok(context.bot, chat_id, uid):
        await ask_start(chat_id, context, uid)


async def post_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await posts.new_by_button(context.bot, update.effective_user.id)


async def morning_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await morning.preview(context.bot, update.effective_user.id, datetime.now(config.TZ))


async def broadcast_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await broadcast_ask(context, update.effective_chat.id, update.effective_user.id)


async def report_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await context.bot.send_message(update.effective_chat.id, report_text(), parse_mode=HTML)


# ================== розділи ==================

async def show_about(chat_id, context, uid=0):
    db.log_ev(uid, "about")
    await send(context.bot, chat_id, promo.about(), kb_nav(), T.PHOTOS.get("about"))


def pajama_keys():
    return [k for k in T.PRODUCTS if k not in T.THERMO]


def card(key):
    """Підпис у каруселі: назва, ціна й розміри з опису моделі."""
    name, text = T.PRODUCTS[key]
    price = re.search(r"<b>Ціна:</b>\s*(\d[\d ]*грн)", text)
    sizes = re.search(r"<b>(?:У наявності|Розміри):</b>\s*([^\n<]+)", text)
    line = [price.group(1)] if price else []
    if sizes:
        line.append(("розміри " if "," in sizes.group(1) else "розмір ") + sizes.group(1).strip())
    return promo.line(f"<b>{name}</b>\n" + " · ".join(line))


async def show_products(chat_id, context, uid=0):
    db.log_ev(uid, "products")
    await show_card(chat_id, context, "")


async def show_card(chat_id, context, key, msg=None):
    """Карусель піжам: одне фото, стрілки міняють його на місці. Без msg або якщо змінити не вийшло, шле нове."""
    keys = pajama_keys()
    if not keys:
        await context.bot.send_message(chat_id, T.CAR_EMPTY, reply_markup=kb([[(T.BTN_WRITE_ME, "write:")], [(T.BTN_HOME, "home")]]))
        return
    n = keys.index(key) if key in keys else 0
    key, total = keys[n], len(keys)
    nav = [(T.CAR_PREV, f"car:{keys[n - 1]}"), (T.CAR_COUNT.format(n=n + 1, total=total), "noop"), (T.CAR_NEXT, f"car:{keys[(n + 1) % total]}")]
    markup = kb([nav if total > 1 else [], [(T.BTN_CAR_MORE, f"prod:{key}"), (T.BTN_CAR_BUY, f"buy:{key}")],
                 [(T.BTN_CAR_LIST, "list"), (T.BTN_HOME, "home")]])
    media = T.PRODUCT_PHOTOS.get(key) or ""
    media = next((m for m in ([media] if isinstance(media, str) else media) if m.lower().endswith((".jpg", ".jpeg", ".png"))), "")
    path = media_path(media)
    if msg and getattr(msg, "photo", None) and path:
        fid_key = f"fid:{media}:{int(os.path.getmtime(path))}"
        fid = db.kv(fid_key)
        f = None if fid else open(path, "rb")
        try:
            m = await msg.edit_media(InputMediaPhoto(fid or f, caption=card(key), parse_mode=HTML), reply_markup=markup)
            if not fid and getattr(m, "photo", None):
                db.kv(fid_key, m.photo[-1].file_id)
            return
        except Exception as e:
            if "not modified" in str(e).lower():  # двічі натиснула ту саму стрілку
                return
            log.warning("carousel %s: %s", key, e)
        finally:
            if f:
                f.close()
    await send(context.bot, chat_id, card(key), markup, media)


async def buy_start(chat_id, context, uid, key):
    """«Замовити цю»: наступне повідомлення йде власниці з темою «Замовлення, модель»."""
    db.log_ev(uid, "order")
    state(uid, f"ask:order:{key}")
    await context.bot.send_message(chat_id, T.ORDER_ONE.format(name=T.PRODUCTS[key][0]), parse_mode=HTML,
                                   reply_markup=kb([[(T.BTN_CANCEL, "ask_cancel")]]))


async def show_list(chat_id, context, edit_msg=None):
    rows = [[(name, f"prod:{key}")] for key, (name, _) in T.PRODUCTS.items() if key not in T.THERMO] + [[(T.BTN_CAR_OPEN, "products")]]
    if launch:
        rows = launch.product_rows() + rows
    rows.append([(T.BTN_HOME, "home")])
    if edit_msg and edit_msg.text:
        try:
            await edit_msg.edit_text(T.PRODUCTS_TITLE, parse_mode=HTML, reply_markup=kb(rows))
            return
        except Exception:
            pass
    await context.bot.send_message(chat_id, T.PRODUCTS_TITLE, parse_mode=HTML, reply_markup=kb(rows))


def thermo_keys():
    return [k for k in T.THERMO if k in T.PRODUCTS]


async def show_thermo(chat_id, context, uid=0):
    """Одна модель відкривається одразу, кілька списком."""
    db.log_ev(uid, "thermo")
    keys = thermo_keys()
    if len(keys) == 1:
        await show_product(chat_id, context, keys[0])
        return
    rows = [[(T.PRODUCTS[k][0], f"prod:{k}")] for k in keys] or [[(T.BTN_PRODUCTS, "products"), (T.BTN_WRITE_ME, "write:")]]
    await context.bot.send_message(chat_id, T.THERMO_TITLE if keys else T.THERMO_EMPTY, parse_mode=HTML,
                                   reply_markup=kb(rows + [[(T.BTN_HOME, "home")]]))


async def show_order(chat_id, context, uid):
    """«Замовити»: наступне повідомлення людини йде власниці з темою «Замовлення»."""
    db.log_ev(uid, "order")
    state(uid, "ask:order")
    await context.bot.send_message(chat_id, T.ORDER, parse_mode=HTML, reply_markup=kb(
        [[(T.BTN_PRODUCTS, "products"), (T.BTN_THERMO, "thermo")], [(T.BTN_CANCEL, "ask_cancel")]]))


async def show_share(chat_id, context, uid):
    db.log_ev(uid, "share")
    link = f"https://t.me/share/url?url={quote(f'https://t.me/{context.bot.username}?start=friend', safe='')}&text={quote(T.SHARE_TEXT, safe='')}"
    await context.bot.send_message(chat_id, T.SHARE, parse_mode=HTML, reply_markup=kb([[(T.BTN_SHARE_SEND, link)], [(T.BTN_HOME, "home")]]))


async def show_product(chat_id, context, key, edit_msg=None):
    text = promo.line(T.PRODUCTS[key][1])
    markup = kb([[(T.BTN_WRITE_ME, f"write:{key}")], ([] if thermo_keys() == [key] else [(T.BTN_BACK, "thermo" if key in T.THERMO else f"car:{key}")]) + [(T.BTN_HOME, "home")]])
    media = T.PRODUCT_PHOTOS.get(key)
    if isinstance(media, (list, tuple)):  # кілька фото: альбом, а під ним опис із кнопками
        if not await send_album(context.bot, chat_id, media) and media:
            await send(context.bot, chat_id, text, markup, media[0])
            return
        await context.bot.send_message(chat_id, text, parse_mode=HTML, reply_markup=markup, disable_web_page_preview=True)
        return
    if edit_msg and edit_msg.text and not media_path(media):
        try:
            await edit_msg.edit_text(text, parse_mode=HTML, reply_markup=markup, disable_web_page_preview=True)
            return
        except Exception:
            pass
    await send(context.bot, chat_id, text, markup, media)


async def show_cabinet(chat_id, context, uid):
    db.log_ev(uid, "cabinet")
    u = db.user(uid) or {}
    since = datetime.fromtimestamp(u.get("joined") or 0, config.TZ).strftime("%d.%m.%Y") if u.get("joined") else "сьогодні"
    extra, markup = "", None
    if launch:
        extra = launch.cabinet_line(uid)
        m = launch.member(uid)
        markup = (launch.pay_more_kb(m) if m else None) or kb([[(T.BTN_LAUNCH, "lc:card")], [(T.BTN_HOME, "home")]])
    markup = markup or kb([[(T.BTN_PRODUCTS, "products")], [(T.BTN_HOME, "home")]])
    await context.bot.send_message(chat_id, T.CABINET.format(name=esc(u.get("name")), since=since, extra=extra or T.CABINET_EMPTY_EXTRA),
                                   parse_mode=HTML, reply_markup=markup)


async def show_contacts(chat_id, context, uid=0):
    db.log_ev(uid, "contacts")
    rows = [[(T.BTN_WRITE_ME, "write:contacts")], [(T.BTN_HOME, "home")]]
    if launch:  # у агенті з продажами «Про мене» живе тут, бо головна кнопка меню зайнята запуском
        rows[1].insert(0, (T.BTN_MAIN, "about"))
    await send(context.bot, chat_id, T.CONTACTS, kb(rows), T.PHOTOS.get("contacts"))


async def ask_start(chat_id, context, uid, topic=""):
    state(uid, f"ask:{topic}")
    await context.bot.send_message(chat_id, T.ASK, parse_mode=HTML,
                                   reply_markup=kb([[(T.BTN_CANCEL, "ask_cancel")]]))


async def show_help(chat_id, context, uid):
    """«Потрібна допомога»: далі людина просто пише, а відповідає talk(). Заодно оновлює нижнє меню."""
    await context.bot.send_message(chat_id, T.HELP + (T.HELP_ADMIN if config.is_admin(uid) else ""), parse_mode=HTML,
                                   reply_markup=kb_bottom(uid))


async def show_admin(chat_id, context, edit_msg=None):
    total, week, src = db.stats()
    sources = "\n".join(f"• {esc(src_name(s))}: {n}" for s, n in src) or "• поки нікого"
    text = T.ADMIN_MENU.format(total=total, week=week, sources=sources)
    rows = [[(T.BTN_CLIENTS, "cl:menu")], [(T.BTN_BROADCAST, "bc"), (T.BTN_REPORT, "report")],
            [(T.BTN_NEW_POST, "pb:new")], [(T.BTN_IG, "ig:show"), (T.BTN_DM, "dm:show")], [(T.BTN_KM, "km:show")], [(T.BTN_MORNING, "mg:show")], [(T.BTN_GROUPS, "pb:groups"), (T.BTN_PLAN, "pb:plan")], [(T.BTN_STATS, "adm")]]
    if launch:
        rows = launch.admin_rows() + rows
    markup = kb(rows)
    if config.is_main(chat_id) and planer.button():
        markup = InlineKeyboardMarkup([[planer.button()], *markup.inline_keyboard])
    if edit_msg:
        try:
            await edit_msg.edit_text(text, parse_mode=HTML, reply_markup=markup)
            return
        except Exception:
            pass
    await context.bot.send_message(chat_id, text, parse_mode=HTML, reply_markup=markup)


# ================== кнопки під повідомленнями ==================

async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    try:
        await q.answer()
    except Exception:
        pass
    uid, chat_id, data = update.effective_user.id, q.message.chat.id, q.data or ""
    if data == "gate":
        if T.CHANNEL and not config.is_admin(uid):
            db.kv(f"gate:{uid}", "")
        if await gate_ok(context.bot, chat_id, uid):
            await context.bot.send_message(chat_id, T.GATE_OK, reply_markup=kb_bottom(uid))
            src = db.kv(f"gate_src:{uid}") or ""
            fresh = db.kv(f"gate_new:{uid}") == "1"
            db.kv(f"gate_src:{uid}", "")
            db.kv(f"gate_new:{uid}", "")
            await after_start(context, chat_id, uid, src, fresh)
        else:
            await context.bot.send_message(chat_id, T.GATE_NOT_YET)
        return
    if not config.is_admin(uid) and not await gate_ok(context.bot, chat_id, uid):
        return
    if (data in ("products", "thermo", "list") or data.startswith("car:")) and state(uid).startswith("ask:order"):
        state(uid, "")  # пішла дивитись моделі: далі це вже не замовлення
    if config.is_admin(uid) and state(uid).startswith("cl:"):
        state(uid, "")  # чекали нотатку чи ім'я, а власниця натиснула іншу кнопку
    if launch and data.startswith("lc:"):
        await launch.on_callback(update, context, data)
    elif data == "home":
        state(uid, "")
        await context.bot.send_message(chat_id, T.MENU_HINT, reply_markup=kb_bottom(uid))
    elif data == "about":
        await show_about(chat_id, context, uid)
    elif data == "noop":  # лічильник «1 з 15»
        return
    elif data == "thermo":
        await show_thermo(chat_id, context, uid)
    elif data == "products":
        await show_products(chat_id, context, uid)
    elif data == "list":
        await show_list(chat_id, context, q.message)
    elif data.startswith("car:"):
        await show_card(chat_id, context, data[4:], q.message)
    elif data.startswith("buy:") and data[4:] in T.PRODUCTS:
        await buy_start(chat_id, context, uid, data[4:])
    elif data.startswith("buy:"):  # модель уже продано, а повідомлення старе
        await context.bot.send_message(chat_id, T.PRODUCT_GONE)
        await show_products(chat_id, context, uid=uid)
    elif data.startswith("prod:") and data[5:] not in T.PRODUCTS:  # кнопка зі старого повідомлення
        await context.bot.send_message(chat_id, T.PRODUCT_GONE)
        await show_products(chat_id, context, uid=uid)
    elif data.startswith("prod:"):
        db.log_ev(uid, "product", data[5:])
        await show_product(chat_id, context, data[5:], q.message)
    elif data.startswith("write:"):
        await ask_start(chat_id, context, uid, data[6:])
    elif data.startswith("ai:pass:"):
        await pass_button(context.bot, update.effective_user, chat_id, int(data[8:]))
    elif config.is_admin(uid) and data.startswith("ai:post:"):
        await post_button(context.bot, uid, int(data[8:]))
    elif data == "ask_cancel":
        state(uid, "")
        await context.bot.send_message(chat_id, T.ASK_CANCELLED, reply_markup=kb_bottom(uid))
    elif config.is_main(uid) and data.startswith("mcp:"):
        await konektor.on_callback(context.bot, data, q.message.message_id)
    elif config.is_admin(uid) and data.startswith("clh:"):
        await oldchats.on_callback(context.bot, uid, data, q.message.message_id)
    elif config.is_admin(uid) and data.startswith("cl:"):
        to = await crm.on_callback(context.bot, uid, data, q.message.message_id)
        if isinstance(to, str):
            await answer_start(context.bot, uid, to)
    elif config.is_admin(uid) and data == "ans":
        await answer_start(context.bot, uid, q.message.message_id)
    elif config.is_admin(uid) and data == "ans_no":
        state(uid, "")
        await context.bot.send_message(chat_id, T.ANSWER_NO, reply_markup=kb_bottom(uid))
    elif config.is_admin(uid) and data in ("as:on", "as:off"):
        await posts._no_buttons(context.bot, uid, q.message.message_id)
        await assistant.switch(context.bot, uid, data[3:])
    elif config.is_admin(uid) and data in ("km:on", "km:off", "km:show"):
        if data != "km:show":
            await posts._no_buttons(context.bot, uid, q.message.message_id)
        await comments.switch(context.bot, uid, data[3:])
    elif config.is_admin(uid) and data in ("dm:on", "dm:off", "dm:show"):
        if data != "dm:show":
            await posts._no_buttons(context.bot, uid, q.message.message_id)
        await direct.switch(context.bot, uid, data[3:])
    elif config.is_admin(uid) and data in ("gd:yes", "gd:no"):  # Direct: чи пускати агента в розмову
        context.application.create_task(direct.decide(context.bot, uid, data == "gd:yes", q.message.message_id), update=update)
    elif config.is_admin(uid) and data in ("ga:yes", "ga:no"):  # те саме в особистих власниці
        context.application.create_task(assistant.decide(context.bot, uid, data == "ga:yes", q.message.message_id), update=update)
    elif config.is_admin(uid) and data.startswith("mg:"):
        await morning.on_callback(context, uid, data)
    elif config.is_admin(uid) and data.startswith("ig:"):
        await instagram.on_callback(context, q, uid, data)
    elif config.is_admin(uid) and data.startswith("pb:"):
        await posts.on_callback(context, q, uid, data)
    elif config.is_admin(uid) and data == "adm":
        await show_admin(chat_id, context, q.message)
    elif config.is_admin(uid) and data == "report":
        await context.bot.send_message(chat_id, report_text(), parse_mode=HTML)
    elif config.is_admin(uid) and launch and data == "members":
        await context.bot.send_message(chat_id, launch.members_text(), parse_mode=HTML)
    elif config.is_admin(uid) and launch and data == "wfptest":
        await launch.wfptest(context.bot, chat_id, uid)
    elif config.is_main(uid) and data.startswith("rs:"):
        await backup.on_callback(context, q, uid, data)
    elif config.is_admin(uid) and data in ("bc", "bc_edit"):
        await broadcast_ask(context, chat_id, uid)
    elif config.is_admin(uid) and data == "bc_go":
        await broadcast(context, chat_id, uid)
    elif config.is_admin(uid) and data == "bc_no":
        state(uid, "")
        db.kv(f"bc_src:{uid}", "")
        await context.bot.send_message(chat_id, T.BC_CANCELLED, reply_markup=kb_bottom(uid))
    else:  # невідома або стара кнопка: не мовчимо
        await context.bot.send_message(chat_id, T.MENU_HINT, reply_markup=kb_bottom(uid))


# ================== відповідь власниці ==================

def answer_target(target):
    """(чат, повідомлення в групі або None, ім'я). У базі: ID людини, «g|група|повідомлення|ім'я» або «d|розмова в Direct|ім'я»."""
    if str(target).startswith("d|"):
        return 0, None, target.split("|", 2)[2]
    if str(target).startswith("k|"):
        return 0, None, target.split("|", 3)[3]
    if str(target).startswith("g|"):
        _, chat, mid, name = target.split("|", 3)
        return int(chat), int(mid), name
    return int(target), None, (db.user(int(target)) or {}).get("name") or "покупчиня"


async def answer_start(bot, uid, mid):
    target = db.kv(f"q:{mid}")
    if not target:
        await bot.send_message(uid, T.ANSWER_LOST)
        return
    _, in_group, name = answer_target(target)
    state(uid, f"ans:{mid}")
    head = T.DM_ANSWER_TO if target.startswith("d|") else T.KM_ANSWER_TO if target.startswith("k|") else T.ANSWER_TO
    await bot.send_message(uid, head.format(name=esc(name), where=T.ANSWER_GROUP if in_group else T.ANSWER_PRIVATE),
                           parse_mode=HTML, reply_markup=kb([[(T.BTN_CANCEL, "ans_no")]]))


async def answer(bot, msg, target, more=False):
    """Надсилає відповідь людині в особисті або в групу під її питанням. Голосове й фото йдуть як є."""
    if str(target).startswith("d|"):
        return await direct.owner_answer(bot, msg, target)
    if str(target).startswith("k|"):
        return await comments.owner_answer(bot, msg, target)
    chat, mid, _ = answer_target(target)
    k = {"reply_parameters": ReplyParameters(mid, allow_sending_without_reply=True)} if mid else {}
    try:
        if msg.text:
            await bot.send_message(chat, T.ANSWER_FROM_OWNER.format(owner=T.OWNER_ROD, text=esc(msg.text)), parse_mode=HTML, **k)
        else:
            if not mid and not more:
                await bot.send_message(chat, T.ANSWER_HEAD.format(owner=T.OWNER_ROD), parse_mode=HTML)
            await bot.copy_message(chat, msg.chat_id, msg.message_id, **k)
        if not mid and not more:
            db.say_add(chat, "owner", (msg.text or msg.caption or T.FILE_BELOW)[:brain.MAX_TEXT])
        if not more:
            await msg.reply_text(T.ADMIN_ANSWER_OK)
    except Exception as e:
        log.warning("answer: %s", e)
        await msg.reply_text(T.ADMIN_ANSWER_FAIL)


# ================== повідомлення людей ==================


async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if not msg or update.effective_chat.type != "private":
        return
    u = update.effective_user
    uid, chat_id = u.id, msg.chat_id
    db.touch_user(uid, u.full_name, u.username or "")
    text = msg.text or ""

    # 1) Кнопки нижнього меню завжди першими: людина не «застрягає» в питанні чи розсилці
    if text in menu_buttons():
        state(uid, "")
        if not await gate_ok(context.bot, chat_id, uid):
            return
        if launch and text == T.BTN_LAUNCH:
            await launch.show_card(context.bot, chat_id, uid)
        elif text == T.BTN_ORDER:
            await show_order(chat_id, context, uid)
        elif text == T.BTN_THERMO:
            await show_thermo(chat_id, context, uid)
        elif text == T.BTN_SHARE:
            await show_share(chat_id, context, uid)
        elif text in (T.BTN_MAIN, T.BTN_MAIN_OLD):
            await show_about(chat_id, context, uid)
        elif text == T.BTN_PRODUCTS:
            await show_products(chat_id, context, uid=uid)
        elif text in (T.BTN_HELP, T.BTN_ASK_OLD):
            await show_help(chat_id, context, uid)
        elif text == T.BTN_CABINET:
            await show_cabinet(chat_id, context, uid)
        elif text == T.BTN_CONTACTS:
            await show_contacts(chat_id, context, uid)
        elif text == T.BTN_ADMIN and config.is_admin(uid):
            await show_admin(chat_id, context)
        return

    # Власниця набрала команду без «/»: «reklama_test», «Reklama test», «direct on»
    if config.is_admin(uid) and not msg.reply_to_message and await commands.bare(HANDLERS, update, context):
        return

    # 2) Власниця відповідає на питання звичайним «Відповісти» в Telegram (або кнопкою ➕, нижче)
    if config.is_admin(uid) and msg.reply_to_message:
        target = db.kv(f"q:{msg.reply_to_message.message_id}")
        if target:
            await answer(context.bot, msg, target)
            return

    if config.is_admin(uid) and text and await crm.on_text(context.bot, uid, text):  # нотатка, місто чи ім'я для картки клієнта
        return

    if config.is_main(uid) and text and await adpost.on_text(context, uid, text):  # посилання, вік чи місто для реклами
        return

    st = state(uid)
    order = config.is_admin(uid) and st not in ("bc_wait", "bc_ready") and not st.startswith("ask") and (not st.startswith("ig") or st.endswith(":auto")) and bool(brain.TASK.match(text))
    if order:  # явне завдання («напиши пост про…») не стає ні відповіддю покупчині, ні правкою поста
        context.application.create_task(do_task(context.bot, uid, text), update=update)
        return

    # Власниця поставила «+» або натиснула ➕ під питанням і пише відповідь
    if config.is_admin(uid):
        if posts.PLUS.fullmatch(text):
            hint = {"bc_wait": T.PLUS_BC_WAIT, "bc_ready": T.PLUS_BC}.get(st) or (T.PLUS_ANSWER if st.startswith("ans:") else "")
            if hint:
                await msg.reply_text(hint)
            elif not instagram.plus(context, uid):
                posts.plus(context, uid)
            return
        album, target = (db.kv(f"ans_album:{uid}") or "|").split("|", 1)
        if not (msg.media_group_id and msg.media_group_id == album):  # решта фото альбому йде тій самій людині
            target = db.kv(f"q:{st[4:]}") if st.startswith("ans:") and not posts.PUB.match(text or msg.caption or "") else ""
        if target:
            state(uid, "")
            if msg.media_group_id:
                db.kv(f"ans_album:{uid}", f"{msg.media_group_id}|{target}")
            await answer(context.bot, msg, target, more=msg.media_group_id == album)
            return

    # 3) Власниця готує розсилку: показуємо прев'ю
    if config.is_admin(uid) and st == "bc_wait":
        db.kv(f"bc_src:{uid}", f"{chat_id}:{msg.message_id}")
        state(uid, "bc_ready")
        await context.bot.copy_message(chat_id, chat_id, msg.message_id)
        n = len([i for i in db.active_ids() if not config.is_admin(i)])
        await context.bot.send_message(chat_id, T.BC_PREVIEW.format(n=n),
                                       reply_markup=kb([[(T.BTN_SEND, "bc_go")], [(T.BTN_EDIT, "bc_edit"), (T.BTN_NOT_NOW, "bc_no")]]))
        return

    # Власниця готує пост в Instagram: фото, альбом чи відео, опис або час до прев'ю
    if config.is_admin(uid) and await instagram.on_message(context, msg, uid):
        return

    # Власниця готує пост у групу чи канал: «Опублікуй у …», голосове, фото, зміни до прев'ю
    if config.is_admin(uid) and await posts.on_message(context, msg, uid):
        return

    # 4) Людина ставить питання: передаємо власниці
    if st.startswith("ask"):
        topic = st.split(":", 1)[1] if ":" in st else ""
        state(uid, "")
        ok, _ = await to_owner(context, msg, u, T.ADMIN_QUESTION, topic, thank=True)
        if ok:
            db.log_ev(uid, "question", topic)
            key, words = topic.removeprefix("order:"), msg.text or msg.caption or ""
            if topic == "order" or topic in T.PRODUCTS or key in T.PRODUCTS:  # решта тем (контакти тощо) це не про покупку
                (crm.asked if topic in T.PRODUCTS else crm.order)(f"t:{uid}", u.full_name, u.username or "", crm.tg_src(uid), {key: ""} if key in T.PRODUCTS else {}, words)
        return

    # 5) Кодові слова продажів (воронки, тест) і службові повідомлення власниці, якщо підключено систему продажів
    if launch and await launch.on_message(context, msg, u):
        return

    # 6) Інший текст власниці це завдання для Claude; людям відповідає Claude, а що не може, йде власниці (talk)
    if config.is_admin(uid) and text:
        context.application.create_task(do_task(context.bot, uid, text), update=update)
        return
    if config.is_admin(uid):
        await msg.reply_text(T.UNKNOWN_ADMIN, reply_markup=kb_bottom(uid))
        return
    if msg.text:  # окремо, щоб інші люди не чекали, поки Claude думає
        context.application.create_task(talk(context, msg, u), update=update)
    else:
        await talk(context, msg, u)


async def unknown_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message:
        await update.message.reply_text(T.MENU_HINT, reply_markup=kb_bottom(update.effective_user.id))


# ================== розсилка ==================

async def broadcast_ask(context, chat_id, uid):
    state(uid, "bc_wait")
    await context.bot.send_message(chat_id, T.BC_ASK, reply_markup=kb([[(T.BTN_CANCEL, "bc_no")]]))


async def broadcast(context, chat_id, uid):
    src = db.kv(f"bc_src:{uid}") or ""
    if state(uid) != "bc_ready" or ":" not in src:
        await context.bot.send_message(chat_id, T.BC_CANCELLED)
        return
    state(uid, "")
    db.kv(f"bc_src:{uid}", "")  # одразу: повторне натискання нічого не розішле
    from_chat, mid = src.split(":")
    ok = fail = 0
    for target in db.active_ids():
        if config.is_admin(target):
            continue
        try:
            await context.bot.copy_message(target, int(from_chat), int(mid))
            ok += 1
        except Forbidden:
            db.set_blocked(target)
            fail += 1
        except Exception as e:
            log.warning("broadcast %s: %s", target, e)
            fail += 1
        await asyncio.sleep(0.06)
    await context.bot.send_message(chat_id, T.BC_DONE.format(ok=ok, fail=fail), reply_markup=kb_bottom(uid))


# ================== звіт власниці о 9:00 ==================

def report_text(day=None):
    """Звіт за вчорашню добу (за Києвом): хто заходив, нові і звідки, що робили. Плюс рядки продажів, якщо є launch."""
    today = (day or datetime.now(config.TZ)).replace(hour=0, minute=0, second=0, microsecond=0)
    a = int((today - timedelta(days=1)).timestamp())
    b = a + 86400
    with db.conn() as c:
        new = [dict(r) for r in c.execute("SELECT src FROM users WHERE joined>=? AND joined<?", (a, b)).fetchall()]
        evs = [dict(r) for r in c.execute("SELECT user_id, ev, extra FROM events WHERE at>=? AND at<?", (a, b)).fetchall()]
    admins = set(config.ADMIN_IDS)
    evs = [e for e in evs if e["user_id"] not in admins and e["user_id"]]
    src = Counter(src_name(r["src"]) for r in new)
    acts = {}
    for e in evs:
        name = T.EV_NAMES.get(e["ev"], e["ev"])
        if e["ev"] == "product" and e["extra"] in T.PRODUCTS:
            name = f"{T.EV_NAMES['product']} «{T.PRODUCTS[e['extra']][0]}»"
        acts.setdefault(name, set()).add(e["user_id"])
    top = sorted(acts.items(), key=lambda x: -len(x[1]))[:10]
    text = T.REPORT.format(
        date=(today - timedelta(days=1)).strftime("%d.%m"), active=len({e["user_id"] for e in evs if e["ev"] not in ("group_q", "biz_q", "dm_q", "km_q") and e["extra"] not in ("group", "biz", "dm", "km")}), new=len(new),
        questions=sum(1 for e in evs if e["ev"] in ("question", "message", "group_q", "biz_q", "dm_q", "km_q")),
        ai=sum(1 for e in evs if e["ev"] == "ai_q"),
        sources="\n".join(f"• {esc(k)}: {v}" for k, v in src.most_common(8)) or T.REPORT_NONE,
        acts="\n".join(f"• {esc(k)}: {len(v)}" for k, v in top) or T.REPORT_NONE)
    if launch:
        text += "\n\n" + launch.report_lines(a, b)
    return text


async def report_job(context):
    now = datetime.now(config.TZ)
    if now.hour < T.REPORT_HOUR or not config.ADMIN_IDS:
        return
    day = now.strftime("%Y-%m-%d")
    if db.kv("report_day") == day:
        return
    text = report_text(now)
    db.kv("report_day", day)  # ДО відправки: після перезапуску другого звіту не буде
    if await notify_admins(context.bot, text):
        return
    tries = int(db.kv(f"report_try:{day}") or 0) + 1  # не дійшло: ще раз за 10 хвилин, до 6 спроб
    db.kv(f"report_try:{day}", tries)
    if tries < 6:
        db.kv("report_day", "")


# ================== помилки, запуск ==================

async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE):
    e = context.error
    if update is None and not context.job and isinstance(e, NetworkError) and not isinstance(e, BadRequest):
        log.warning("network: %s", e)  # обірвався зв'язок з Telegram, агент сам підключається знову
        now = int(time.time())
        if not db.kv("net_first"):
            db.kv("net_first", now)
        db.kv("net_last", now)
        return
    log.exception("error", exc_info=context.error)
    try:
        if isinstance(update, Update) and not update.business_message and update.effective_chat and update.effective_chat.type == "private":
            await context.bot.send_message(update.effective_chat.id, T.ERROR_USER)
    except Exception:
        pass
    await notify_admins(context.bot, T.ADMIN_ERROR.format(err=esc(str(context.error)[:300])))


async def network_job(context):
    """Зв'язок повернувся: про короткий обрив мовчимо, про довгий кажемо власниці один раз."""
    first, last = int(db.kv("net_first") or 0), int(db.kv("net_last") or 0)
    if not first or time.time() - last < 120:
        return
    db.kv("net_first", "")
    if last - first >= T.NET_LONG * 60:
        a, b = (datetime.fromtimestamp(x, config.TZ).strftime("%H:%M") for x in (first, last))
        await notify_admins(context.bot, T.ADMIN_NET.format(a=a, b=b))


async def post_init(app: Application):
    db.init()
    posts.setup()
    instagram.setup()
    crm.setup()
    adpost.setup()
    oldchats.setup()
    planer.setup()
    await posts.after_restart(app.bot)
    if launch:
        launch.setup()
    await commands.setup_menu(app.bot)
    # «Агента оновлено»: один раз на кожну нову версію з texts.VERSION
    if db.kv("version") != T.VERSION:
        db.kv("version", T.VERSION)
        await notify_admins(app.bot, T.ADMIN_UPDATED.format(version=T.VERSION, notes="\n".join(f"• {n}" for n in T.NOTES)) + "\n\n" + backup.disk_line() + "\n" + await brain.check() + "\n" + await direct.check() + "\n" + await comments.check())
    elif backup.disk_ok() is False:
        await posts.tell_main(app.bot, T.DISK_BAD)
    await commands.refresh_lists(app.bot)


# Кожна команда з T.COMMANDS має тут свою функцію. Меню й /admin оновляться самі.
HANDLERS = {"start": start, "menu": menu_cmd, "zvyazok": contact_cmd,
            "admin": commands.admin_cmd, "stats": commands.stats_cmd, "post": post_cmd, "plan": posts.plan_cmd, "instagram": instagram.cmd,
            "pryvitannia": morning_cmd, "rozsylka": broadcast_cmd, "grupy": posts.groups_cmd, "zvit": report_cmd, "asystent": assistant.cmd, "direct": direct.cmd, "komentari": comments.cmd,
            "reklama_test": reklama.test_cmd, "reklama_idei": reklama.ideas_cmd, "reklama_post": adpost.cmd, "reklama_stat": adstat.cmd, "planer": planer.cmd, "konektor": konektor.cmd, "kopiia": backup.copy_cmd, "vidnovyty": backup.restore_cmd, "myid": myid}


def main():
    if not config.BOT_TOKEN:
        raise SystemExit("Немає BOT_TOKEN. Додайте його в Railway → Variables.")
    posts.on_task = do_task
    app = ApplicationBuilder().token(config.BOT_TOKEN).post_init(post_init).build()
    private = filters.ChatType.PRIVATE  # у групах агент мовчить, там тільки пости власниці
    assistant.add_handlers(app)
    # Переслане повідомлення, що починається з «/», це не команда, а звичайний пост
    app.add_handler(MessageHandler(private & filters.FORWARDED & filters.COMMAND, on_message))
    commands.add_handlers(app, HANDLERS, unknown_command)
    backup.add_handlers(app)
    posts.add_handlers(app)
    instagram.add_handlers(app)
    direct.add_handlers(app)
    adpost.add_handlers(app)
    adpeople.add_handlers(app)
    adstat.add_handlers(app)
    adctl.add_handlers(app)
    oldchats.add_handlers(app)
    comments.add_handlers(app)
    konektor.add_handlers(app)
    group.add_handlers(app)
    morning.add_handlers(app)
    app.add_handler(CallbackQueryHandler(on_callback))
    if launch:
        launch.add_handlers(app)  # /grupa і задачі продажів за розкладом
    app.add_handler(MessageHandler(private & ~filters.COMMAND & ~filters.StatusUpdate.ALL, on_message))
    app.add_handler(MessageHandler(private & filters.COMMAND, unknown_command))
    app.job_queue.run_repeating(report_job, interval=600, first=60)  # звіт о 9:00, один раз на день
    app.job_queue.run_repeating(network_job, interval=60, first=50)
    app.add_error_handler(on_error)
    log.info("Агент запускається")
    app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=False)  # повідомлення за час оновлення не губимо


if __name__ == "__main__":
    main()
