"""Статистика реклами: /reklama_stat і короткий звіт о 21:00, поки реклама йде. Лише читає, нічого не змінює й не витрачає.
Список кампаній і їхній стан дає Zernio (також тих, які власниця запускала сама), цифри беремо прямо в Meta одним запитом на весь кабінет."""
import json
import logging
import time
from datetime import datetime

from telegram.error import TelegramError

import adpeople
import adpost
import config
import db
import posts
import reklama
import texts as T

log = logging.getLogger("agent.adstat")
esc = posts.esc
HOUR = 21
TALKS = ("onsite_conversion.messaging_conversation_started_7d", "onsite_conversion.total_messaging_connection")  # так розмови називає Meta
LIVE = ("active", "review", "issues", "sending")
SHOW_LIVE, SHOW_OLD = 6, 3


def number(x):
    try:
        return float(x or 0)
    except (TypeError, ValueError):
        return 0.0


def actions(x):
    """Дії: у Meta це список, у Zernio словник."""
    return {a.get("action_type"): number(a.get("value")) for a in x if isinstance(a, dict)} if isinstance(x, list) else {k: number(v) for k, v in (x or {}).items()}


def talks(m):
    got = actions(m.get("actions"))
    return int(next((got[k] for k in TALKS if k in got), 0))


def state_of(c):
    """Один стан із двох полів: чи показується і що сказала перевірка Meta."""
    s, r = str(c.get("status") or ""), str(c.get("reviewStatus") or "")
    if s in ("completed", "cancelled", "paused"):
        return s
    if "rejected" in (s, r):
        return "rejected"
    if r == "with_issues" and s in ("active", "pending_review"):
        return "issues"
    if s == "pending_review" or (r == "in_review" and s == "active"):
        return "review"
    return s if s in ("active", "error") else "unknown"


def why_of(c):
    """Що саме каже Meta про проблему."""
    said = [str(i.get("error_summary") or i.get("error_message") or "") for i in c.get("issuesInfo") or c.get("campaignIssuesInfo") or [] if isinstance(i, dict)]
    said += [str(c["rejectionReason"])] if c.get("rejectionReason") else []
    return esc("; ".join(dict.fromkeys(x for x in said if x))[:300])


async def numbers(conn, preset):
    """Свіжі цифри Meta по кампаніях: {номер кампанії: рядок}."""
    out, cursor = {}, ""
    for _ in range(5):
        d = await reklama.call("POST", "/metrics/platform-queries/meta-ads", {
            "accountId": conn, "adAccountId": reklama.AD_ACCOUNT, "level": "campaign", "datePreset": preset,
            "fields": ["campaign_id", "spend", "impressions", "reach", "actions"], **({"cursor": cursor} if cursor else {})})
        out.update({str(r["campaign_id"]): r for r in d.get("data") or [] if r.get("campaign_id")})
        cursor = (d.get("pagination") or {}).get("nextCursor") or ""
        if not cursor:
            break
    return out


async def collect(today=False):
    """Усі кампанії кабінету з нашими позначками. today: ще й цифри за сьогодні."""
    lines, conn, cab = await reklama._connection()
    if not cab:
        raise reklama.AdError(T.AS_NO_CAB)
    d = await reklama.call("GET", f"/ad-accounts/{cab['id']}/campaigns", params={"include": "ads", "sort": "created-desc", "limit": 100})
    ours, out = {}, []
    for a in adpost.rows("sending", "active", "paused", "unsure"):
        ours[a["id"]] = a
    for c in d.get("data") or []:
        cid = str(c.get("platformCampaignId") or "")
        a = next((a for a in ours.values() if cid and (a["ids"].get("platformCampaignId") == cid or (
            not a["ids"].get("platformCampaignId") and a["body"] and str(c.get("campaignName") or "").startswith(json.loads(a["body"])["name"])))), None)
        if a:
            ours.pop(a["id"])
        ads = [x for s in c.get("adSets") or [] for x in s.get("ads") or []]
        out.append({"cid": cid, "name": str(c.get("campaignName") or "?"), "c": c, "state": state_of(c), "our": a, "old": c.get("metrics") or {},
                    "ad": ads[0].get("platformAdId") if len(ads) == 1 else ""})
    for a in reversed(list(ours.values())):  # щойно запущені: Zernio ще не додав їх у список
        out.insert(0, {"cid": str(a["ids"].get("platformCampaignId") or ""), "name": json.loads(a["body"])["name"] if a["body"] else f"№{a['id']}", "c": {}, "our": a, "old": {}, "ad": "",
                       "state": a["status"] if a["status"] in ("sending", "unsure") else "unknown"})
    for x in out:  # свіжий стан прямо з Meta: наші й ті, що йдуть
        ad = (x["our"] or {}).get("ids", {}).get("platformAdId") or x["ad"]
        fresh = x["our"] and x["our"]["end_at"] > time.time() - 86400
        if ad and (fresh or x["state"] in ("active", "review", "issues")):
            try:
                live = await reklama.call("GET", f"/ads/{ad}/live-status")
                if live.get("statusReadAt"):
                    x["c"] = {**x["c"], **{k: live.get(k) for k in ("status", "reviewStatus", "issuesInfo")}}
                    x["state"] = state_of(x["c"])
            except reklama.AdError as e:
                log.warning("live status: %s", e)
        if x["our"] and x["state"] in ("active", "unknown") and x["our"]["end_at"] <= time.time():
            x["state"] = "completed"
    got, day, stored = {}, {}, False
    try:
        got = await numbers(conn, "maximum")
        day = await numbers(conn, "today") if today else {}
    except reklama.AdError as e:  # живі цифри не прийшли: беремо збережені в Zernio
        log.warning("live numbers: %s", e)
        stored = True
    for x in out:
        x["all"] = x["old"] if stored else got.get(x["cid"], {})
        x["today"] = None if stored or not today else day.get(x["cid"], {})
    return out, stored, (f"/ad-accounts/{cab['id']}", {"connectionId": conn})


def money(x):
    return f"${x:.2f}"


def zero(x):
    """Чому немає показів."""
    if x["state"] == "active" and x["our"] and time.time() - x["our"]["sent_at"] < 86400:
        return T.AS_ZERO["fresh"]
    return T.AS_ZERO.get(x["state"], T.AS_ZERO["unknown"])


def block(x, short=False):
    m, our, now = x["all"], x["our"], time.time()
    title = T.AS_OUR.format(n=our["id"], models=esc(adpost.names(our))) if our else T.AS_OTHER.format(name=esc(x["name"][:80]))
    out = [title, T.AS_STATE.get(x["state"], T.AS_STATE["unknown"])]
    why = why_of(x["c"]) if x["state"] in ("rejected", "issues", "error") else ""
    out += [T.AD_META_SAYS.format(err=why)] if why else []
    if our and our["end_at"] > now and x["state"] in LIVE + ("paused", "unknown"):
        out.append(T.AS_END.format(end=adpost.ago(our["end_at"])))
    if x["state"] in ("sending", "unsure"):
        return "\n".join(out)
    spend, shows, n = number(m.get("spend")), int(number(m.get("impressions"))), talks(m)
    if x.get("today") is not None and x["state"] in LIVE:
        t = x["today"]
        out.append(T.AS_TODAY.format(spend=money(number(t.get("spend"))), shows=int(number(t.get("impressions"))), talks=talks(t)))
    out.append(T.AS_SPEND.format(spend=money(spend)) + (T.AS_OF.format(total=our["total"]) if our else ""))
    if shows:
        out.append((T.AS_SHOWS_SHORT if short else T.AS_SHOWS).format(shows=shows, reach=int(number(m.get("reach")))))
        out.append(T.AS_TALKS.format(n=n, cost=money(spend / n)) if n else T.AS_NO_TALKS)
    else:
        out.append(zero(x))
    mine = len(adpeople.people(ad_id=our["ids"]["platformAdId"])) if our and our["ids"].get("platformAdId") else 0
    return "\n".join(out + ([T.AS_MARKED.format(n=mine)] if mine else []))


def keys(shown):
    """Кнопки керування: лише для реклам, які запустив агент."""
    got = [[(T.BTN_RC.format(n=x["our"]["id"]), f"rc:card:{x['our']['id']}")] for x in shown if x["our"] and x["our"]["status"] in ("active", "paused")]
    return posts.kb(got) if got else None


async def blockers(where):
    """Реклама ввімкнена, а показів немає: чи не заважає кабінет або картка."""
    try:
        d = await reklama.call("POST", where[0] + "/health-checks", params=where[1])
    except reklama.AdError:
        return []
    return [reklama._fact(c) for c in d.get("checks") or [] if c.get("id") in ("account_status", "payment", "spend_cap") and c.get("status") in ("error", "missing")]


async def stat():
    got, stored, where = await collect(today=True)
    live = [x for x in got if x["state"] in LIVE or x["state"] == "unsure" or (x["our"] and x["our"]["end_at"] > time.time())]
    old = [x for x in got if x not in live and (x["our"] or number(x["all"].get("spend")))][:SHOW_OLD]
    if not live and not old:
        return T.AS_NONE, None
    out = [T.AS_HEAD] + ([block(x) for x in live[:SHOW_LIVE]] or [T.AS_NOW_NONE])
    if len(live) > SHOW_LIVE:
        out.append(T.AS_MORE.format(n=len(live) - SHOW_LIVE))
    if any(x["state"] == "active" and not number(x["all"].get("impressions")) for x in live):
        out += ["\n".join(bad)] if (bad := await blockers(where)) else []
    if old:
        out += [T.AS_OLD_HEAD] + [block(x, short=True) for x in old]
    return "\n\n".join(out + [T.AS_STORED if stored else T.AS_NOTE]), keys(live[:SHOW_LIVE] + old)


async def cmd(update, context):
    await reklama._run(update, context, "stat", T.AS_WAIT, stat)


# ================== звіт о 21:00 ==================

async def evening():
    """(текст або "", які кампанії зараз ідуть, кнопки). Закінчену показуємо один раз, підсумком."""
    before, now = json.loads(db.kv("adp_live") or "[]"), time.time()
    got, stored, _ = await collect(today=True)
    live = [x for x in got if x["state"] in LIVE]
    done = [x for x in got if x not in live and (x["cid"] in before or (x["our"] and x["state"] == "completed" and now - 86400 < x["our"]["end_at"] <= now))]
    if not live and not done:
        return "", [], None
    out = [T.AS_EVENING.format(date=f"{datetime.now(config.TZ):%d.%m}")] + [block(x, short=True) for x in (live + done)[:SHOW_LIVE]]
    return "\n\n".join(out + ([T.AS_STORED] if stored else [])), [x["cid"] for x in live if x["cid"]], keys((live + done)[:SHOW_LIVE])


async def job(context):
    now = datetime.now(config.TZ)
    day = f"{now:%Y-%m-%d}"
    if not config.ZERNIO_API_KEY or not HOUR <= now.hour < HOUR + 2 or db.kv("adp_day") == day:
        return
    try:
        text, live, markup = await evening()
    except reklama.AdError as e:
        if now.hour == HOUR:  # до 22:00 пробуємо ще
            return log.warning("evening: %s", e)
        db.kv("adp_day", day)
        if json.loads(db.kv("adp_live") or "[]") or adpost.running():
            await posts.tell_main(context.bot, T.AS_EVENING_BAD.format(why=e))
        return
    if text:
        db.kv("adp_day", day)  # до відправки: після перезапуску не повториться
        try:
            await posts.say(context.bot, config.MAIN_ID, text, markup)
        except TelegramError as e:
            log.warning("evening send: %s", e)
            db.kv("adp_day", "")
            return
    db.kv("adp_day", day)
    db.kv("adp_live", json.dumps(live))


def add_handlers(app):
    app.job_queue.run_repeating(job, interval=300, first=70, job_kwargs={"max_instances": 1, "coalesce": True, "misfire_grace_time": 120})
