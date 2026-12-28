"""Старі розмови з Direct → картки клієнтів («Клієнти» → «📥 Зібрати старі розмови»). Лише читає, людям нічого не шле.
Спершу рахує й питає власницю, потім по кілька розмов за раз розкладає їх через Claude: замовляла / питала / незрозуміло.
Телефони, картки й дані для відправки до Claude НЕ йдуть: hide() забирає їх, місто шукає сама програма. Наявні картки не чіпаємо."""
import asyncio
import json
import logging
import re
import time

from telegram.error import TelegramError

import brain
import config
import crm
import db
import direct
import instagram
import posts
import texts as T

log = logging.getLogger("agent.oldchats")
BATCH, EVERY = 8, 30      # Zernio дозволяє 60 запитів на хвилину на все разом, решта лишається Direct і коментарям
READ, TEXT = 60, 9000     # скільки останніх повідомлень і знаків розмови дивимось
SIZES = ["", "S", "M", "L", "XL", "2XL", "3XL"]
KINDS = {"order": "old", "asked": "ask", "unclear": "unk"}  # «other» картки не отримує
STREET = re.compile(r"(?<!\w)(?!Розмір|Обхват|Зріст|Груди|Стегна|Тал|Вага|Ціна|Півобхват|Довжина)[А-ЯІЇЄҐ][\w'’ʼ-]{3,}(?: [А-ЯІЇЄҐ][\w'’ʼ-]+)?,? (?:буд\.? ?)?\d{1,3}[а-яіА-ЯІ]?(?!\w)(?! ?(?:грн|см|шт|розмір))")
_tasks, _tries = set(), {}


def setup(path=None):
    with db.conn(path) as c:
        c.execute("CREATE TABLE IF NOT EXISTS oldchats (conv TEXT PRIMARY KEY, name TEXT, nick TEXT, at INTEGER, kind TEXT DEFAULT '')")


def st(value=None):
    """Стан збору: {"do": "count" / "ask" / "run" / "stop", "uid", "mid"}. Порожньо: нічого не йде."""
    if value is None:
        return json.loads(db.kv("crm_old") or "{}")
    db.kv("crm_old", json.dumps(value))
    return value


def tally():
    with db.conn() as c:
        return {r[0]: r[1] for r in c.execute("SELECT kind, COUNT(*) FROM oldchats GROUP BY kind").fetchall()}


# ================== кнопки ==================

async def on_callback(bot, uid, data, mid):
    act, now = data.split(":")[1], st()
    if act == "count":
        if now.get("do") == "run":
            return await progress(bot, now)
        if now.get("do") == "stop":
            return await posts.say(bot, uid, T.OC_STOPPED.format(**nums()), posts.kb([[(T.BTN_OC_GO, "clh:go")], [(T.BTN_CL_BACK, "cl:menu")]]))
        if any(not t.done() for t in _tasks):
            return await posts.say(bot, uid, T.OC_COUNTING)
        await posts.say(bot, uid, T.OC_COUNTING)
        t = asyncio.create_task(count(bot, uid))  # окремо: покупчині не чекають, поки рахуємо
        _tasks.add(t)
        t.add_done_callback(_tasks.discard)
    elif act == "go" and now.get("do") in ("ask", "stop"):
        await posts._no_buttons(bot, uid, mid)
        m = await posts.say(bot, uid, T.OC_RUN.format(**nums()), posts.kb([[(T.BTN_OC_STOP, "clh:stop")]]))
        st({"do": "run", "uid": uid, "mid": m.message_id})
    elif act == "stop" and now.get("do") == "run":
        st({**now, "do": "stop"})
        await posts._no_buttons(bot, uid, now["mid"])
        await posts.say(bot, uid, T.OC_STOPPED.format(**nums()), posts.kb([[(T.BTN_OC_GO, "clh:go")], [(T.BTN_CL_BACK, "cl:menu")]]))
    else:
        await crm.show(bot, uid, crm.menu(), mid)


def nums():
    n = tally()
    left, all_ = n.get("", 0), sum(n.values())
    return {"done": all_ - left, "all": all_, "left": left, "minutes": max(1, round(left / BATCH * EVERY / 60))}


async def count(bot, uid):
    """Знаходить усі розмови й показує, скільки їх. Карток ще не створює."""
    try:
        await direct.access()
        found, cursor = {}, ""
        for _ in range(100):
            d = await direct.call("GET", "/conversations", params={"accountId": db.kv("dm_acc"), "limit": 100, **({"cursor": cursor} if cursor else {})})
            for c in d.get("data") or []:
                if c.get("id"):
                    found[c["id"]] = c
            cursor = (d.get("pagination") or {}).get("nextCursor") or ""
            if not cursor:
                break
            await asyncio.sleep(1)
    except direct.DMError as e:
        return await posts.say(bot, uid, T.OC_FAIL.format(why=e), posts.kb([[(T.BTN_CL_BACK, "cl:menu")]]))
    except Exception:
        log.exception("count")
        return await posts.say(bot, uid, T.OC_FAIL.format(why=T.IG_WHY_UNKNOWN), posts.kb([[(T.BTN_CL_BACK, "cl:menu")]]))
    new = {k: c for k, c in found.items() if not crm.by_key(f"d:{k}")}
    with db.conn() as c:
        c.execute("DELETE FROM oldchats")
        c.executemany("INSERT INTO oldchats (conv, name, nick, at) VALUES (?,?,?,?)", [
            (k, str(x.get("participantName") or x.get("participantUsername") or "")[:80], str(x.get("participantUsername") or "").lstrip("@")[:64],
             int(instagram._ts(x.get("lastMessageAt")) or 0) if x.get("lastMessageAt") else 0) for k, x in new.items()])
    if not new:
        st({})
        return await posts.say(bot, uid, T.OC_NONE if not found else T.OC_ALL_HAVE.format(n=len(found)), posts.kb([[(T.BTN_CL_BACK, "cl:menu")]]))
    st({"do": "ask", "uid": uid})
    first = min((r for r in (int(instagram._ts(x["lastMessageAt"]) or 0) for x in new.values() if x.get("lastMessageAt")) if r), default=0)
    await posts.say(bot, uid, T.OC_FOUND.format(n=len(new), since=T.OC_SINCE.format(day=crm.day(first)) if first else "", have=T.OC_HAVE.format(n=len(found) - len(new)) if len(found) > len(new) else "",
                                                cost=f"{max(0.1, len(new) * 0.002):.1f}".replace(".", ","), minutes=nums()["minutes"]),
                    posts.kb([[(T.BTN_OC_YES, "clh:go")], [(T.BTN_CL_BACK, "cl:menu")]]))


# ================== розбір ==================

def hide(text, mine):
    """Те, що можна показати Claude. mine: слова магазину (у них буває слово «відділення», але не чужа адреса)."""
    if not mine and (direct.SHIP.search(text) or brain.PRIVATE.search(text)):
        return T.OC_HIDDEN
    return STREET.sub(T.OC_HIDDEN_ADDR, brain.PRIVATE.sub(T.OC_HIDDEN_NUM, text))


def talk_of(msgs):
    """([рядки для Claude], слова людини для пошуку міста, коли було останнє повідомлення)"""
    lines, said, size = [], [], 0
    for m in reversed(msgs):
        mine = m.get("direction") != "incoming"
        text = (m.get("message") or "").strip()
        if text and not mine:
            said.append(text)
        size += len(text[:700])
        if size < TEXT:
            lines.append({"хто": "магазин" if mine else "людина", "текст": hide(text[:700], mine) if text else T.OC_FILE})
    return lines[::-1], "\n".join(said[::-1]), max((direct.at(m) for m in msgs), default=0)


async def sort_out(row):
    """Повертає вид розмови: old / ask / unk (створено картку), other (картка не потрібна), have (уже є)."""
    conv = row["conv"]
    if crm.by_key(f"d:{conv}"):
        return "have"
    lines, said, last = talk_of(await direct.read(conv, READ))
    if not said:
        return "other"
    names = {**{k: v[0] for k, v in T.PRODUCTS.items()}, **T.SOLD}
    d = await brain._ask(config.CLAUDE_PEOPLE, T.BRAIN_OLD.format(models="\n".join(f"{k}: {v}" for k, v in names.items())), {"розмова": lines},
                         brain._obj(kind={"type": "string", "enum": [*KINDS, "other"]}, models={"type": "array", "items": {"type": "string", "enum": list(names)}},
                                    item={"type": "string"}, size={"type": "string", "enum": SIZES}), 2000, "low", 40)
    if d.get("kind") not in KINDS:
        return "other"
    size = d.get("size") or ""
    keys = list(dict.fromkeys(k for k in d.get("models") or [] if k in names))[:3]
    items = [[names[k], size if len(keys) == 1 else ""] for k in keys]
    item = re.sub(r"\s+", " ", str(d.get("item") or "")).strip()[:60]
    seen = " ".join(x["текст"] for x in lines).lower()
    if not items and item and not re.search(r"\d{3}", item) and any(w[:4] in seen for w in re.findall(r"\w{4,}", item.lower())):  # лише те, про що справді писали
        items = [[item, size]]
    kind = KINDS[d["kind"]]
    city = next((c for c in (crm.city_of(x) for x in reversed(said.split("\n"))) if c), "")
    crm.add_old(f"d:{conv}", row["name"], row["nick"], T.CL_FROM_DM, items, city, kind, last or row["at"] or int(time.time()))
    return kind


async def job(context):
    now, bot = st(), context.bot
    if now.get("do") != "run" or time.time() < direct._wait[0]:
        return
    with db.conn() as c:
        part = [dict(r) for r in c.execute("SELECT * FROM oldchats WHERE kind='' ORDER BY at DESC LIMIT ?", (BATCH,)).fetchall()]
    if not part:
        return await finish(bot, now)
    limit = asyncio.Semaphore(4)

    async def one(row):
        async with limit:
            try:
                return row, await sort_out(row), None
            except (direct.DMError, brain.BrainError) as e:
                return row, "", e
            except Exception as e:
                log.exception("old chat")
                return row, "", e
    stop = None
    for row, kind, e in await asyncio.gather(*(one(r) for r in part)):
        if e:
            if (isinstance(e, direct.DMError) and e.hard) or (isinstance(e, brain.BrainError) and e.kind in ("money", "bad_key", "no_key")):
                stop = e
                continue
            if time.time() < direct._wait[0]:  # Zernio просить зачекати: це не помилка розмови
                continue
            n = _tries[row["conv"]] = _tries.get(row["conv"], 0) + 1
            if n < 4:
                continue
            kind = "fail"
        with db.conn() as c:
            c.execute("UPDATE oldchats SET kind=? WHERE conv=?", (kind, row["conv"]))
    if st().get("do") != "run":  # власниця зупинила, поки розбирали
        return
    if stop:
        st({**now, "do": "stop"})
        await posts._no_buttons(bot, now["uid"], now["mid"])
        return await posts.say(bot, now["uid"], T.OC_TROUBLE.format(why=stop, **nums()), posts.kb([[(T.BTN_OC_GO, "clh:go")], [(T.BTN_CL_BACK, "cl:menu")]]))
    if nums()["left"]:
        await progress(bot, now)
    else:
        await finish(bot, now)


async def progress(bot, now):
    try:
        await bot.edit_message_text(T.OC_RUN.format(**nums()), chat_id=now["uid"], message_id=now["mid"], parse_mode=posts.HTML,
                                    reply_markup=posts.kb([[(T.BTN_OC_STOP, "clh:stop")]]))
    except TelegramError as e:
        log.info("progress: %s", e)


async def finish(bot, now):
    n = tally()
    st({})
    _tries.clear()
    await posts._no_buttons(bot, now["uid"], now["mid"])
    text = T.OC_DONE.format(old=n.get("old", 0), ask=n.get("ask", 0), unk=n.get("unk", 0), other=n.get("other", 0)) + (T.OC_DONE_FAIL.format(n=n["fail"]) if n.get("fail") else "")
    await posts.say(bot, now["uid"], text, posts.kb([[(T.BTN_CLIENTS, "cl:menu")]]))


def add_handlers(app):
    app.job_queue.run_repeating(job, interval=EVERY, first=45, job_kwargs={"max_instances": 1, "coalesce": True, "misfire_grace_time": 60})
