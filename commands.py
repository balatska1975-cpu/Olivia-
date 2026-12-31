"""Команди агента: меню біля поля вводу, закріплений список /admin і статистика /stats.
ОДИН список усіх команд: T.COMMANDS у texts.py. Меню й /admin будуються з нього самі.
Нова команда = рядок у T.COMMANDS + функція в HANDLERS у bot.py."""
import json
import logging
import re
from datetime import datetime

from telegram import (BotCommand, BotCommandScopeAllPrivateChats, BotCommandScopeChat, BotCommandScopeDefault,
                      MenuButtonCommands)
from telegram.error import BadRequest, TelegramError
from telegram.ext import CommandHandler, filters

import config
import db
import posts
import texts as T

log = logging.getLogger("agent.commands")
esc = posts.esc


def visible(uid=None):
    """Команди, які бачить людина. all: усі, admin: власниця й помічниці, main: тільки головна власниця (копії бази)."""
    ok = {"all"} | ({"admin"} if config.is_admin(uid) else set()) | ({"main"} if config.is_main(uid) else set())
    return [c for c in T.COMMANDS if c[3] in ok]


def allowed(name, uid):
    return name in T.COMMANDS_OPEN or any(c[0] == name for c in visible(uid))


async def setup_menu(bot):
    """Меню біля поля вводу: клієнтам їхні команди, власниці всі. У групах меню немає."""
    def items(uid=None):
        return [BotCommand(name, title) for name, title, _, _ in visible(uid)]
    try:
        await bot.set_my_commands(items(), scope=BotCommandScopeAllPrivateChats())
        await bot.delete_my_commands(scope=BotCommandScopeDefault())
        await bot.set_chat_menu_button(menu_button=MenuButtonCommands())
    except TelegramError as e:
        log.warning("menu: %s", e)
    for a in config.ADMIN_IDS:
        try:
            await bot.set_my_commands(items(a), scope=BotCommandScopeChat(a))
        except TelegramError as e:
            log.warning("admin menu %s: %s", a, e)


BARE = re.compile(r"\s*/?\s*([a-z][a-z_ ]{2,30}?)(?:\s+(on|off|https?://\S+))?\s*", re.I | re.A)


async def bare(handlers, update, context):
    """Команда, набрана без «/». True: виконали. Звичайний текст сюди не потрапляє: збігтися має все повідомлення."""
    m = BARE.fullmatch(update.message.text or "")
    name = re.sub(r"[ _]+", "_", m[1].strip().lower()) if m else ""
    if name not in handlers or not allowed(name, update.effective_user.id):
        return False
    posts.state(update.effective_user.id, "")
    context.args = [m[2]] if m[2] else []
    await handlers[name](update, context)
    return True


# ================== /admin: закріплений список ==================

def list_text(uid):
    def rows(own):
        return "\n\n".join(f"/{n} <b>{esc(t)}</b>\n{esc(about)}" for n, t, about, who in visible(uid) if (who != "all") == own)
    return T.ADMIN_LIST.format(own=rows(True), common=rows(False))


def _saved(uid):
    return json.loads(db.kv(f"admin_list:{uid}") or "{}")


async def send_list(bot, uid):
    """Новий список униз чату, він же закріплений. Старий відкріплюємо."""
    old, text = _saved(uid), list_text(uid)
    m = await posts.say(bot, uid, text)
    db.kv(f"admin_list:{uid}", json.dumps({"mid": m.message_id, "text": text}))
    try:
        await bot.pin_chat_message(uid, m.message_id, disable_notification=True)
        if old.get("mid"):
            await bot.unpin_chat_message(uid, old["mid"])
    except TelegramError as e:
        log.warning("pin list: %s", e)


async def refresh_lists(bot):
    """Після оновлення: якщо команди змінились, закріплений список оновлюється сам."""
    for a in config.ADMIN_IDS:
        old, text = _saved(a), list_text(a)
        if old.get("text") == text:
            continue
        try:
            if old.get("mid"):
                try:
                    await bot.edit_message_text(text, chat_id=a, message_id=old["mid"], parse_mode=posts.HTML)
                    db.kv(f"admin_list:{a}", json.dumps({"mid": old["mid"], "text": text}))
                    continue
                except BadRequest as e:  # повідомлення видалили: надсилаємо нове
                    log.info("edit list: %s", e)
            await send_list(bot, a)
        except TelegramError as e:
            log.warning("list %s: %s", a, e)


async def admin_cmd(update, context):
    await send_list(context.bot, update.effective_user.id)


# ================== /stats ==================

def src_name(src):
    if src in T.PRODUCTS:
        return f"модель «{T.PRODUCTS[src][0]}»"
    if src in T.SOLD:
        return f"модель «{T.SOLD[src]}»"
    return T.SRC_NAMES.get(src or "", src)


def stats_text(username):
    s = db.full_stats()
    by = dict(s["src"])
    main = [(k, by.pop(k, 0)) for k in T.SRC_LINKS]
    rest = sorted(by.items(), key=lambda x: -x[1])
    more = sum(n for _, n in rest[12:])
    line = "• {}: <b>{}</b>".format
    last = [T.STATS_PERSON.format(name=esc((u["name"] or "")[:60]) or "без імені", nick=f" @{esc(u['username'])}" if u["username"] else "",
                                  src=esc(src_name(u["src"])), when=f"{datetime.fromtimestamp(u['joined'] or 0, config.TZ):%d.%m о %H:%M}")
            for u in s["last"]]
    return T.STATS.format(
        total=s["total"], day=s["day"], week=s["week"], blocked=s["blocked"],
        links="\n".join(line(esc(src_name(k)), n) for k, n in main),
        others="\n".join([line(esc(src_name(k)), n) for k, n in rest[:12]] + ([line("інші", more)] if more else [])) or T.STATS_NOBODY,
        last="\n".join(f"{i}. {x}" for i, x in enumerate(last, 1)) or T.STATS_NOBODY,
        urls="\n".join(f"{esc(src_name(k))}:\nhttps://t.me/{username}?start={k}" for k in T.SRC_LINKS))


async def stats_cmd(update, context):
    await posts.say(context.bot, update.effective_user.id, stats_text(context.bot.username))


# ================== підключення ==================

def add_handlers(app, handlers, unknown):
    """handlers: {"команда": функція}. Чужим службові команди відповідають так само, як невідомі."""
    names = {c[0] for c in T.COMMANDS}
    if names != set(handlers):
        raise SystemExit(f"Команди в T.COMMANDS і HANDLERS не збігаються: {names ^ set(handlers)}")

    def guard(name, fn):
        async def run(update, context):
            u, chat = update.effective_user, update.effective_chat
            if u and allowed(name, u.id):
                await fn(update, context)
            elif chat and chat.type == "private":
                await unknown(update, context)
        return run
    for name, fn in handlers.items():
        where = filters.UpdateType.MESSAGE & (filters.ALL if name in T.COMMANDS_GROUPS else filters.ChatType.PRIVATE)
        app.add_handler(CommandHandler(name, guard(name, fn), filters=where))
