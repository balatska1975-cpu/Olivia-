"""Люди з реклами: хто написав у Direct після натискання на рекламу. Позначка referral від Zernio (GET /conversations, include=referral).
Окремо від direct.py: лише читає список розмов раз на хвилину й пише власниці. Людям нічого не надсилає, працює і з вимкненим Direct.
Zernio пам'ятає ПЕРШУ рекламу, яка привела людину: якщо вона вже писала раніше, нової позначки може не бути."""
import json
import logging
import time

from telegram.error import TelegramError

import config
import db
import direct
import instagram
import posts
import reklama
import texts as T

log = logging.getLogger("agent.adpeople")
LIMIT = 50
_acc, _bad = {}, [0]


def ad_row(ad_id):
    """Наша реклама за номером у Meta. None: її запустили не через агента."""
    if not ad_id:
        return None
    with db.conn() as c:
        for r in c.execute("SELECT id, ids, spec FROM ads WHERE ids LIKE ?", (f"%{ad_id}%",)).fetchall():
            if str(json.loads(r["ids"] or "{}").get("platformAdId") or "") == str(ad_id):
                return {"id": r["id"], "models": json.loads(r["spec"]).get("models") or []}
    return None


def models_of(conv):
    """Моделі з реклами, яка привела саме цю людину. Порожньо: не знаємо."""
    mine = ad_row(db.kv(f"dm_adid:{conv}"))
    return mine["models"] if mine else []


def people(since=0, ad_id=None):
    """Хто прийшов з реклами: [{conv, ad, at}]. Для звіту."""
    with db.conn() as c:
        got = [{"conv": r[0][4:], **json.loads(r[1])} for r in c.execute("SELECT key, value FROM kv WHERE key LIKE 'adp:%'").fetchall()]
    return [x for x in got if x["at"] >= since and (ad_id is None or x["ad"] == ad_id)]


async def fetch(limit=LIMIT):
    """Останні розмови з позначкою, звідки людина."""
    if "id" not in _acc:
        _acc["id"] = await reklama.ig_account()
    d = await reklama.call("GET", "/conversations", params={"accountId": _acc["id"], "include": "referral", "limit": limit})
    return [c for c in d.get("data") or [] if c.get("id")]


def is_ad(c):
    return (c.get("referral") or {}).get("kind") == "ad"


async def scan(bot):
    first = not db.kv("adp_from")
    if first:
        db.kv("adp_from", int(time.time()))
    start = int(db.kv("adp_from"))
    for c in await fetch():
        if not is_ad(c) or db.kv(f"adp:{c['id']}"):
            continue
        conv, r = c["id"], c["referral"]
        came, ad = int(instagram._ts(r.get("capturedAt")) or time.time()), str(r.get("adId") or "")
        if came >= start - 300 and not await tell(bot, c, r, ad):  # давніших лише позначаємо, без повідомлень
            continue  # не дійшло: спробуємо за хвилину
        db.kv(f"adp:{conv}", json.dumps({"ad": ad, "at": came}))
        db.kv(f"dm_ad:{conv}", came)  # цю позначку читають копія розмови, картка клієнта й відповіді в Direct
        db.kv(f"dm_adid:{conv}", ad)


async def tell(bot, c, r, ad):
    mine = ad_row(ad)
    if mine:
        what = T.AP_OURS.format(models=posts.esc(", ".join(T.PRODUCTS[k][0] for k in mine["models"] if k in T.PRODUCTS) or T.RK_ANY_MODEL), n=mine["id"])
    else:
        what = T.AP_OTHER.format(head=f" «{posts.esc(str(r['headline'])[:80])}»" if r.get("headline") else "")
    name = str(c.get("participantName") or c.get("participantUsername") or T.DM_NOBODY)
    try:
        m = await posts.say(bot, config.MAIN_ID, T.AP_NEW.format(who=direct.person(c), what=what), posts.kb([[(T.BTN_ANSWER, "ans")], [(T.BTN_CARD, "cl:q")]]))
    except TelegramError as e:
        log.warning("ad person: %s", e)
        return False
    db.kv(f"dm_nick:{c['id']}", str(c.get("participantUsername") or "").lstrip("@"))
    db.kv(f"q:{m.message_id}", f"d|{c['id']}|{name}")  # щоб працювали «Відповісти» і «Картка клієнта»
    return True


async def job(context):
    if not config.ZERNIO_API_KEY or not config.MAIN_ID or time.time() < direct._wait[0]:
        return
    try:
        await scan(context.bot)
        _bad[0] = 0
    except reklama.AdError as e:
        _acc.clear()
        _bad[0] += 1
        day = time.strftime("%Y-%m-%d")
        if _bad[0] == 30 and db.kv("adp_warn") != day:  # півгодини поспіль: кажемо раз на день
            db.kv("adp_warn", day)
            await posts.tell_main(context.bot, T.AP_BAD.format(why=e))


async def check():
    """Рядок для /reklama_test: чи справді Zernio передає позначки на живих розмовах."""
    try:
        got = await fetch(100)
    except reklama.AdError as e:
        return T.AP_TEST_BAD.format(why=e)
    n = sum(map(is_ad, got))
    return T.AP_TEST_OK.format(n=n, all=len(got)) if n else T.AP_TEST_NONE.format(all=len(got))


def add_handlers(app):
    reklama.people_check = check
    app.job_queue.run_repeating(job, interval=60, first=55, job_kwargs={"max_instances": 1, "coalesce": True, "misfire_grace_time": 60})
