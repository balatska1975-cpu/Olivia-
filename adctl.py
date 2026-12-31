"""Керування рекламою, яку запустив агент: ⏸ Пауза, ▶️ Продовжити, ➕ Додати днів, 🔁 Нові люди, 🎯 Показати повторно.
Пауза спрацьовує одразу. Усе, що витрачає гроші, лише після окремої кнопки із сумою. Нову рекламу (🔁 і 🎯) запускає adpost.py зі своїм підсумком.
У Meta завжди йдуть кінцеві числа (уся сума й дата), а не «додай ще», тому повтор після обриву нічого не подвоює."""
import asyncio
import json
import logging
import time
from datetime import datetime

from telegram.error import TelegramError
from telegram.ext import CallbackQueryHandler

import adpost
import adstat
import config
import db
import posts
import reklama
import texts as T
from reklama import AdError

log = logging.getLogger("agent.adctl")
say, kb = posts.say, posts.kb
ASK = 1800      # стільки діє кнопка підтвердження
GIVE_UP = 3600  # стільки перевіряємо, чим закінчилась зміна після обриву


def note(aid, **spec):
    """Дописує в рекламу службові поля. None прибирає поле."""
    a = adpost.get(aid)
    s = {k: v for k, v in {**a["spec"], **spec}.items() if v is not None or k not in spec}
    with db.conn() as c:
        c.execute("UPDATE ads SET spec=? WHERE id=?", (json.dumps(s, ensure_ascii=False), aid))
    return adpost.get(aid)


def take(aid, act):
    """Підтвердження діє один раз. Повертає його або None."""
    ask = adpost.get(aid)["spec"].get("ask") or {}
    if ask.get("act") != act or time.time() - ask["at"] > ASK:
        return None
    note(aid, ask=None)
    return ask


def buttons(a):
    i, left = a["id"], a["end_at"] > time.time()
    rows = []
    if a["status"] == "active" and left:
        rows.append([(T.BTN_RC_PAUSE, f"rc:pause:{i}")] + ([(T.BTN_RC_ADD, f"rc:add:{i}")] if a["spec"]["days"] < adpost.MAX_DAYS else []))
    elif a["status"] == "paused" and left:
        rows.append([(T.BTN_RC_RESUME, f"rc:resume:{i}")])
    if a["status"] in ("active", "paused"):
        rows += [[(T.BTN_RC_NEW, f"rc:new:{i}")], [(T.BTN_RC_AGAIN, f"rc:again:{i}")], [(T.BTN_RC_REFRESH, f"rc:card:{i}")]]
    return kb(rows) if rows else None


async def card(bot, uid, a):
    try:
        await adpost.sync()
    except AdError as e:
        log.warning("card sync: %s", e)
    got, stored, _ = await adstat.collect(today=True)
    x = next((x for x in got if x["our"] and x["our"]["id"] == a["id"]), None)
    a = adpost.get(a["id"])
    await say(bot, uid, (adstat.block(x) if x else T.RC_NO_DATA.format(n=a["id"])) + ("\n\n" + T.AS_STORED if stored else ""), buttons(a))


# ================== зміни в Meta ==================

def adset(a):
    return a["ids"].get("adSetId") or a["ids"].get("platformAdSetId")


def ready(a):
    """Чи знаємо всі номери цієї реклами в Meta."""
    if not (a["ids"].get("campaignId") or a["ids"].get("platformCampaignId")) or not adset(a) or not a["ids"].get("platformAdId"):
        raise AdError(T.RC_NO_IDS)


async def patch(path, body):
    """Зміна з кінцевими числами. True: Meta прийняла. False: відповіді немає, треба дивитись, що вийшло. AdError: відмова."""
    for i in range(3):
        try:
            await reklama.call("PATCH", path, body)
            return True
        except AdError as e:
            if 400 <= e.code < 500 and e.code != 429:
                raise AdError(adpost.plain_why(e), e.code, e.name)
            log.warning("patch %s: %s", path, e)
            await asyncio.sleep(3 * (i + 1))
    return False


def campaign(a):
    return f"/campaigns/{a['ids'].get('campaignId') or a['ids'].get('platformCampaignId')}"


async def budget(a):
    """Що зараз стоїть у Meta: (уся сума в центах, дата завершення)."""
    d = await reklama.call("GET", f"/ad-sets/{adset(a)}", params={"accountId": a["spec"]["by"]["connectionId"], "fields": "lifetime_budget,end_time"})
    f = d.get("platformFields") or {}
    try:
        cents = int(float(f.get("lifetime_budget") or 0))
        end = datetime.strptime(str(f.get("end_time")), "%Y-%m-%dT%H:%M:%S%z").timestamp()
    except (TypeError, ValueError):
        raise AdError(T.RC_NO_BUDGET)
    if not cents:  # сума стоїть на рівні кампанії: такого ми не створюємо, тож не чіпаємо
        raise AdError(T.RC_NO_BUDGET)
    return cents, end


def change(total, end):
    return {"budget": {"amount": total, "type": "lifetime"}, "platformSpecificData": {"endDate": adpost.iso(end)}}


async def pause(bot, uid, a):
    ready(a)
    try:
        ok = await patch(campaign(a), {"status": "paused"})
    except AdError as e:
        return await say(bot, uid, T.RC_PAUSE_BAD.format(why=e))
    if not ok:
        try:
            ok = await adpost.live(a) == "paused"
        except AdError:
            ok = False
    if not ok:
        return await say(bot, uid, T.RC_PAUSE_BAD.format(why=T.IG_WHY_ZERNIO))
    adpost.move(a["id"], "active", "paused")
    await say(bot, uid, T.RC_PAUSED.format(n=a["id"], end=adpost.ago(a["end_at"])), buttons(adpost.get(a["id"])))


async def left_of(a):
    """(витрачено, скільки лишилось, нова дата завершення). Дату посуваємо так, щоб після паузи не вийшло більше за суму на день."""
    try:
        got = await adstat.numbers(a["spec"]["by"]["connectionId"], "maximum")
    except AdError as e:
        raise AdError(T.RC_NO_SPEND.format(why=e))
    spent = adstat.number((got.get(str(a["ids"].get("platformCampaignId"))) or {}).get("spend"))
    left = a["total"] - spent
    if left < 1:
        raise AdError(T.RC_NO_MONEY)
    end = -int(-(time.time() + left / a["usd"] * 86400) // 600) * 600
    return spent, left, end if end > a["end_at"] + 1800 else a["end_at"]


async def ask_resume(bot, uid, a):
    ready(a)
    if await adpost.live(a) == "active":
        adpost.move(a["id"], "paused", "active")
        return await say(bot, uid, T.RC_ALREADY, buttons(adpost.get(a["id"])))
    await adpost.sync()
    adpost.room(a)
    spent, left, end = await left_of(a)
    note(a["id"], ask={"act": "resume", "at": int(time.time())})
    await say(bot, uid, T.RC_RESUME_ASK.format(n=a["id"], models=posts.esc(adpost.names(a)), left=adstat.money(left), spent=adstat.money(spent), total=a["total"], usd=a["usd"],
                                               end=adpost.ago(end), moved=T.RC_MOVED if end > a["end_at"] else ""),
              kb([[(T.BTN_RC_RESUME_GO.format(left=adstat.money(left)), f"rc:resumego:{a['id']}")], [(T.BTN_RC_NO, f"rc:no:{a['id']}")]]))


async def resume(bot, uid, a):
    _, left, end = await left_of(a)
    a = adpost.get(a["id"])
    adpost.room(a)
    if a["end_at"] <= time.time() or not adpost.move(a["id"], "paused", "active"):  # спершу займаємо місце в денному ліміті
        raise AdError(T.RC_OVER)
    a = note(a["id"], pend={"act": "resume", "total": a["total"], "end": end, "days": a["spec"]["days"], "at": int(time.time()), "uid": uid})
    try:
        ok = end <= a["end_at"] or await patch(f"/ad-sets/{adset(a)}", {"platformSpecificData": {"endDate": adpost.iso(end)}})
        ok = ok and await patch(campaign(a), {"status": "active"})
    except AdError as e:
        undo(a)
        return await say(bot, uid, T.RC_RESUME_BAD.format(why=e))
    await finish(bot, a) if ok else await settle(bot, a)


async def ask_days(bot, uid, a):
    room = adpost.MAX_DAYS - a["spec"]["days"]
    await say(bot, uid, T.RC_ADD_ASK.format(n=a["id"], days=a["spec"]["days"], max=adpost.MAX_DAYS, usd=a["usd"]),
              kb([[(T.BTN_RC_DAYS.format(d=d, sum=d * a["usd"]), f"rc:days:{a['id']}:{d}") for d in range(1, room + 1)][i:i + 2] for i in range(0, room, 2)] + [[(T.BTN_RC_NO, f"rc:no:{a['id']}")]]))


def longer(a, d):
    """Нові кінцеві числа, якщо додати d днів. Межі ті самі, що й для запуску."""
    days = a["spec"]["days"] + d
    if a["status"] != "active" or a["end_at"] < time.time() + 1800:
        raise AdError(T.RC_OVER)
    if d < 1 or days > adpost.MAX_DAYS or a["usd"] > adpost.MAX_USD or a["total"] + a["usd"] * d > adpost.MAX_USD * adpost.MAX_DAYS:
        raise AdError(T.RC_LIMIT)
    return days, a["total"] + a["usd"] * d, a["end_at"] + d * 86400


async def ask_add(bot, uid, a, d):
    ready(a)
    days, total, end = longer(a, d)
    if await adpost.live(a) != "active":
        raise AdError(T.RC_NOT_LIVE)
    cents, _ = await budget(a)
    if cents != a["total"] * 100:  # суму змінили в Ads Manager: наші числа її б затерли
        raise AdError(T.RC_CHANGED)
    try:
        await reklama.call("POST", f"/ad-sets/{adset(a)}/validations", change(total, end))
    except AdError as e:
        raise AdError(adpost.plain_why(e))
    note(a["id"], ask={"act": "add", "d": d, "total": total, "at": int(time.time())})
    await say(bot, uid, T.RC_ADD_SURE.format(n=a["id"], models=posts.esc(adpost.names(a)), d=d, usd=a["usd"], more=d * a["usd"], old=a["total"], total=total, end=adpost.ago(end)),
              kb([[(T.BTN_RC_ADD_GO.format(more=d * a["usd"]), f"rc:addgo:{a['id']}")], [(T.BTN_RC_NO, f"rc:no:{a['id']}")]]))


async def add(bot, uid, a, ask):
    days, total, end = longer(a, ask["d"])
    if total != ask["total"]:
        raise AdError(T.RC_OLD)
    a = note(a["id"], pend={"act": "add", "total": total, "end": end, "days": days, "at": int(time.time()), "uid": uid})
    try:
        ok = await patch(f"/ad-sets/{adset(a)}", change(total, end))
    except AdError as e:
        undo(a)
        return await say(bot, uid, T.RC_ADD_BAD.format(why=e))
    await finish(bot, a) if ok else await settle(bot, a)


def undo(a):
    if a["spec"]["pend"]["act"] == "resume":
        adpost.move(a["id"], "active", "paused")
    note(a["id"], pend=None)


def record(a):
    """Записує нову суму й дату в нашу базу."""
    p = a["spec"]["pend"]
    with db.conn() as c:
        c.execute("UPDATE ads SET total=?, end_at=? WHERE id=?", (p["total"], max(int(p["end"]), a["end_at"]), a["id"]))
    return note(a["id"], pend=None, days=p["days"])


async def finish(bot, a):
    p = a["spec"]["pend"]
    a = record(a)
    await say(bot, p["uid"], (T.RC_RESUMED if p["act"] == "resume" else T.RC_ADDED).format(n=a["id"], total=a["total"], end=adpost.ago(a["end_at"])), buttons(a))


async def settle(bot, a):
    """Зв'язок обірвався посередині: дивимось у Meta, що вийшло. Самі нічого вдруге не міняємо."""
    p = a["spec"]["pend"]
    try:
        done = await adpost.live(a) == "active" if p["act"] == "resume" else (await budget(a))[0] >= p["total"] * 100
    except AdError as e:
        log.warning("settle: %s", e)
        if time.time() - p["at"] > GIVE_UP:  # вважаємо, що гроші додано: так ліміт не перевищимо
            record(a)
            return await say(bot, p["uid"], T.RC_UNSURE.format(n=a["id"]))
        if not p.get("told"):
            note(a["id"], pend={**p, "told": 1})
            await say(bot, p["uid"], T.RC_CHECKING)
        return
    if done:
        return await finish(bot, a)
    undo(a)
    await say(bot, p["uid"], T.RC_NOT_DONE.format(n=a["id"]), buttons(adpost.get(a["id"])))


async def job(context):
    """Після перезапуску чи обриву доводимо почате."""
    for a in adpost.rows("active", "paused"):
        if a["spec"].get("pend"):
            adpost.task(context, a["spec"]["pend"]["uid"], f"ctl:{a['id']}", settle(context.bot, a))


# ================== 🔁 і 🎯 ==================

async def repeat(bot, uid, a, crowd):
    """Чернетка нової реклами з тим самим дописом. Гроші підуть лише після підсумку й кнопки «✅ Так, запустити»."""
    s = a["spec"]
    models = [k for k in s["models"] if k in T.PRODUCTS]
    if s["models"] and not models:
        raise AdError(T.RC_SOLD)
    n = adpost.new(uid, s["src"])
    chosen = not s["src"].get("clip") or s["text"] is not None
    adpost.edit(n, models=models, texts=s["texts"], text=s["text"], ages=s["ages"], gender=s["gender"], city=s["city"], usd=s["usd"], crowd=crowd,
                days=s["days"] if s["days"] in adpost.DAYS else 3, screen="set" if chosen else "models")
    text, markup = adpost.view(n)
    await say(bot, uid, (T.RC_NEW if crowd == "new" else T.RC_AGAIN) + "\n\n" + text, markup)


# ================== кнопки ==================

async def on_button(update, context):
    q = update.callback_query
    uid, bot = q.from_user.id, context.bot
    if not config.is_main(uid):
        return await q.answer()
    act, aid, arg = (q.data[3:].split(":") + [""])[:3]
    a = adpost.get(int(aid)) if aid.isdigit() else None
    if not a or a["status"] not in ("active", "paused"):
        return await q.answer(T.RC_OLD_BTN, show_alert=True)
    if a["spec"].get("pend") or f"ctl:{aid}" in adpost._working:
        return await q.answer(T.RK_WAIT)
    ask = None
    if act in ("resumego", "addgo"):
        ask = take(a["id"], act[:-2])
        if not ask:
            return await q.answer(T.RC_OLD_BTN, show_alert=True)
    await q.answer()
    if act in ("no", "resumego", "addgo", "days"):  # підтвердження більше не потрібне
        try:
            await q.edit_message_reply_markup(None)
        except TelegramError as e:
            log.info("buttons: %s", e)
    if act == "no":
        note(a["id"], ask=None)
        return await say(bot, uid, T.RC_CANCELLED)
    work = {"card": lambda: card(bot, uid, a), "pause": lambda: pause(bot, uid, a), "resume": lambda: ask_resume(bot, uid, a), "resumego": lambda: resume(bot, uid, a),
            "add": lambda: ask_days(bot, uid, a), "days": lambda: ask_add(bot, uid, a, int(arg)), "addgo": lambda: add(bot, uid, a, ask),
            "new": lambda: repeat(bot, uid, a, "new"), "again": lambda: repeat(bot, uid, a, "again")}.get(act)
    if work:
        adpost.task(context, uid, f"ctl:{aid}", work())


def add_handlers(app):
    app.add_handler(CallbackQueryHandler(on_button, pattern=r"^rc:"))
    app.job_queue.run_repeating(job, interval=60, first=50, job_kwargs={"max_instances": 1, "coalesce": True, "misfire_grace_time": 60})
