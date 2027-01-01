"""Резервна копія бази: щодня о T.COPY_HOUR файлом головній власниці (з кнопкою відновлення), /kopiia зараз, /vidnovyty відновлення з файлу.
Копії йдуть ТІЛЬКИ в чат головної власниці (перший номер в ADMIN_ID). У папку на GitHub їх класти не можна: там дані людей."""
import json
import logging
import os
import sqlite3
import tempfile
import time
from contextlib import closing
from datetime import datetime

from telegram.error import TelegramError
from telegram.ext import MessageHandler, filters

import config
import adpost
import crm
import db
import instagram
import oldchats
import planer
import posts
import texts as T

log = logging.getLogger("agent.backup")
MAX_FILE = 20 * 1024 * 1024   # більший файл Telegram не дає агентові завантажити
NEED = {"users": {"user_id", "name", "username", "src", "joined", "last_seen", "blocked"},
        "kv": {"key", "value"}, "events": {"user_id", "ev", "extra", "at"}}
# Що після відновлення беремо з ПОТОЧНОЇ бази: щоб нічого не вийшло вдруге і розмови не обірвались
KEEP = ("report_day", "report_try:", "copy_", "m_sent", "m_shown", "m_plan", "m_next", "m_skip", "remind_day", "gate_warn",
        "version", "admin_list:", "q:", "ai_warn:", "as_", "dm_", "km_", "adp", "mcp_", "pl_")
FRESH = ("st:", "pv:", "bc_src:", "ans_album:", "album:", "pub_", "net_", "ig_", "restore:", "thanks:", "gthanks:", "crm_")  # старе з копії відкидаємо


# ================== диск ==================

def disk_ok():
    """True: база на диску, False: зникне після оновлення, None: агент працює не на Railway."""
    mount = os.environ.get("RAILWAY_VOLUME_MOUNT_PATH", "")
    if not mount:
        on_railway = any(k.startswith("RAILWAY_") for k in os.environ)
        return False if on_railway else None
    path, mount = os.path.realpath(config.DB_PATH), os.path.realpath(mount)
    return os.path.commonpath([path, mount]) == mount


def disk_line():
    return {True: T.DISK_OK, False: T.DISK_BAD, None: T.DISK_UNKNOWN}[disk_ok()]


# ================== копія ==================

def snapshot(path):
    """Цілісна копія бази, навіть якщо в цю мить хтось пише агентові."""
    with closing(sqlite3.connect(config.DB_PATH)) as src, closing(sqlite3.connect(path)) as dst:
        src.backup(dst)
    look(path)


def look(path):
    """Перевіряє файл копії. Повертає, скільки в ньому людей. ValueError, якщо файл не підходить."""
    try:
        with closing(sqlite3.connect(path)) as c:
            if c.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise ValueError("damaged")
            if c.execute("SELECT 1 FROM sqlite_master WHERE type IN ('trigger','view')").fetchone():
                raise ValueError("strange")
            for table, cols in NEED.items():
                if not cols <= {r[1] for r in c.execute(f"PRAGMA table_info({table})")}:
                    raise ValueError(f"no {table}")
            return people(c)
    except sqlite3.Error as e:
        raise ValueError(str(e))


def people(c):
    ids = config.ADMIN_IDS
    return c.execute(f"SELECT COUNT(*) FROM users WHERE user_id NOT IN ({','.join('?' * len(ids))})", ids).fetchone()[0]


async def send_copy(bot, caption=None, silent=False):
    now = datetime.now(config.TZ)
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "copy.db")
        snapshot(path)
        n, big = look(path), os.path.getsize(path) > MAX_FILE
        text = (caption or T.COPY_CAPTION).format(date=f"{now:%d.%m.%Y}", n=n) + (T.COPY_BIG if big else "")
        with open(path, "rb") as f:
            name = f"kopiia_{now:%Y-%m-%d_%H-%M}.db"
            m = await bot.send_document(config.MAIN_ID, f, filename=name, caption=text, disable_notification=silent,
                                        reply_markup=None if big else posts.kb([[(T.BTN_RESTORE, "rs:ask:0")]]))
        if m.document:  # у старому повідомленні Telegram може вже не віддати файл, тому пам'ятаємо його самі
            db.kv(f"copy_file:{m.message_id}", json.dumps([m.document.file_id, name]))


async def copy_cmd(update, context):
    try:
        await send_copy(context.bot)
    except Exception as e:
        log.exception("copy")
        return await posts.say(context.bot, config.MAIN_ID, T.COPY_FAIL.format(err=posts.esc(e)))
    if disk_ok() is False:
        await posts.say(context.bot, config.MAIN_ID, T.DISK_BAD)


async def job(context):
    """Щохвилини: чи не час нічної копії. Не вийшло: ще раз за 10 хвилин, до 6 спроб, потім кажемо власниці."""
    now = datetime.now(config.TZ)
    day = f"{now:%Y-%m-%d}"
    if not config.MAIN_ID or now.hour < T.COPY_HOUR or db.kv("copy_day") == day:
        return
    tried = json.loads(db.kv("copy_try") or "null") or ["", 0, 0]
    n = tried[1] if tried[0] == day else 0
    if n and time.time() - tried[2] < 600:
        return
    db.kv("copy_try", json.dumps([day, n + 1, int(time.time())]))
    try:
        await send_copy(context.bot, silent=True)
        db.kv("copy_day", day)
    except Exception as e:
        log.exception("night copy")
        if n + 1 >= 6:
            db.kv("copy_day", day)
            await posts.tell_main(context.bot, T.COPY_FAIL.format(err=posts.esc(e)))


# ================== відновлення ==================

async def restore_cmd(update, context):
    """Файл з підписом /vidnovyty або /vidnovyty у відповідь на файл. Спершу перевіряємо файл і питаємо."""
    msg, bot, uid = update.effective_message, context.bot, update.effective_user.id
    doc = msg.document or (msg.reply_to_message.document if msg.reply_to_message else None)
    if not doc:
        return await posts.say(bot, uid, T.RESTORE_HOW)
    if (doc.file_size or 0) > MAX_FILE:
        return await posts.say(bot, uid, T.RESTORE_BIG)
    await ask(bot, uid, doc.file_id, doc.file_name)


async def ask(bot, uid, file_id, name):
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "new.db")
        try:
            await _download(bot, file_id, path)
            n = look(path)
        except ValueError as e:
            log.warning("restore file: %s", e)
            return await posts.say(bot, uid, T.RESTORE_BAD)
        except TelegramError as e:
            return await posts.say(bot, uid, T.RESTORE_FAIL.format(err=posts.esc(e)))
    with db.conn() as c:
        now_n = people(c)
    key = str(time.time_ns())
    db.kv(f"restore:{uid}", json.dumps([key, file_id, int(time.time())]))
    await posts.say(bot, uid, T.RESTORE_ASK.format(file=posts.esc(name), n=n, now=now_n),
                    posts.kb([[(T.BTN_YES, f"rs:yes:{key}"), (T.BTN_NO, f"rs:no:{key}")]]))


async def on_callback(context, q, uid, data):
    bot = context.bot
    _, act, key = data.split(":")
    if act == "ask":  # кнопка під копією: сама нічого не міняє, лише питає
        doc = getattr(q.message, "document", None)
        file = [doc.file_id, doc.file_name] if doc else json.loads(db.kv(f"copy_file:{q.message.message_id}") or "null")
        return await (ask(bot, uid, *file) if file else posts.say(bot, uid, T.RESTORE_HOW))
    saved = json.loads(db.kv(f"restore:{uid}") or "null")
    await posts._no_buttons(bot, uid, q.message.message_id)
    if not saved or saved[0] != key or time.time() - saved[2] > 3600:
        return await posts.say(bot, uid, T.RESTORE_OLD)
    db.kv(f"restore:{uid}", "")  # одразу: друге натискання нічого не зробить
    if act != "yes":
        return await posts.say(bot, uid, T.RESTORE_NO)
    try:
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "new.db")
            await _download(bot, saved[1], path)
            look(path)
            await send_copy(bot, T.COPY_BEFORE)  # не дійшла копія поточного: не відновлюємо
            merge(path)
            n = look(path)
            with closing(sqlite3.connect(path)) as src, closing(sqlite3.connect(config.DB_PATH)) as dst:
                src.backup(dst)
    except Exception as e:
        log.exception("restore")
        return await posts.say(bot, uid, T.RESTORE_FAIL.format(err=posts.esc(e)))
    await posts.say(bot, uid, T.RESTORE_DONE.format(n=n))


async def _download(bot, file_id, path):
    await (await bot.get_file(file_id)).download_to_drive(path)


def merge(path):
    """Готує файл копії до заміни: оновлює старі таблиці й переносить з поточної бази те, що вже відбулось."""
    db.init(path)
    posts.setup(path)
    instagram.setup(path)
    crm.setup(path)
    oldchats.setup(path)
    adpost.setup(path)
    planer.setup(path)
    now = int(time.time())
    with closing(sqlite3.connect(config.DB_PATH)) as live, db.conn(path) as c:
        live.row_factory = sqlite3.Row
        for key in [r[0] for r in c.execute("SELECT key FROM kv").fetchall()]:
            if key.startswith(FRESH):
                c.execute("DELETE FROM kv WHERE key=?", (key,))
        for r in live.execute("SELECT key, value FROM kv").fetchall():
            if r["key"].startswith(KEEP + FRESH):
                c.execute("INSERT OR REPLACE INTO kv (key, value) VALUES (?,?)", (r["key"], r["value"]))
        # Розмови з агентом беремо поточні: ліміт на добу й контекст не збиваються
        c.execute("DELETE FROM dialog")
        for r in live.execute("SELECT id, user_id, role, text, ai, passed, at FROM dialog").fetchall():
            c.execute("INSERT INTO dialog (id, user_id, role, text, ai, passed, at) VALUES (?,?,?,?,?,?,?)", tuple(r))
        # Пости Instagram беремо поточні: їх розклад і файли живуть поза копією
        c.execute("DELETE FROM igposts")
        for r in live.execute("SELECT * FROM igposts").fetchall():
            c.execute(f"INSERT INTO igposts ({', '.join(r.keys())}) VALUES ({','.join('?' * len(r))})", tuple(r))
        c.execute("DELETE FROM ads")  # реклама: лише поточна, щоб не забути, що вже запущено
        for r in live.execute("SELECT * FROM ads").fetchall():
            c.execute(f"INSERT INTO ads ({', '.join(r.keys())}) VALUES ({','.join('?' * len(r))})", tuple(r))
        crm.merge(live, c)
        planer.merge(live, c)
        c.execute("DELETE FROM oldchats")  # збір старих розмов: поточний
        for r in live.execute("SELECT * FROM oldchats").fetchall():
            c.execute("INSERT INTO oldchats (conv, name, nick, at, kind) VALUES (?,?,?,?,?)", tuple(r))
        # Пост, який після копії вже вийшов або скасований, лишається таким: удруге не публікуємо
        known = {(r["id"], r["created"]): dict(r) for r in live.execute("SELECT * FROM posts").fetchall()}
        for r in c.execute("SELECT id, created, status, at FROM posts").fetchall():
            cur = known.get((r["id"], r["created"]))
            if cur:
                c.execute(f"UPDATE posts SET {', '.join(k + '=?' for k in cur)} WHERE id=?", (*cur.values(), r["id"]))
            elif r["status"] == "sending" or (r["status"] == "scheduled" and r["at"] <= now + 60):
                c.execute("UPDATE posts SET status='unsure' WHERE id=?", (r["id"],))
        # Нові пости отримають нові номери: старі кнопки не спрацюють на чужий пост
        top = max([k[0] for k in known] + [c.execute("SELECT COALESCE(MAX(id),0) FROM posts").fetchone()[0],
                  *[r[0] for r in c.execute("SELECT seq FROM sqlite_sequence WHERE name='posts'").fetchall()]])
        c.execute("DELETE FROM sqlite_sequence WHERE name='posts'")
        c.execute("INSERT INTO sqlite_sequence (name, seq) VALUES ('posts', ?)", (top,))


def add_handlers(app):
    if config.MAIN_ID:
        app.add_handler(MessageHandler(filters.ChatType.PRIVATE & filters.UpdateType.MESSAGE & filters.User(config.MAIN_ID)
                                       & filters.Document.ALL & filters.CaptionRegex(r"^\s*/vidnovyty\b"), restore_cmd))
    app.job_queue.run_repeating(job, interval=60, first=40)
