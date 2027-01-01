"""«Мій планер»: сторінка всередині Telegram (Mini App) лише для головної власниці. Сторінка planer.html, адреса PUBLIC_URL/planer.
Вхід: підпис initData від Telegram (звіряємо ключем агента) і номер головної власниці. Без них сервер даних не віддає.
Усе лежить в одній таблиці plan: рядок = справа, гроші, ціль тощо. Прибране не стираємо, а позначаємо gone: відновлення з копії його не поверне.
Instagram читає Zernio, поради пише Claude, обоє лише за кнопкою. Людям планер нічого не надсилає."""
import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import threading
import time
from collections import defaultdict
from datetime import date, datetime, timedelta
from urllib.parse import parse_qsl
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo

import brain
import config
import crm
import db
import instagram
import posts
import reklama
import texts as T

log = logging.getLogger("agent.planer")
HERE = os.path.dirname(os.path.abspath(__file__))
PREFIX = "/planer"
FRESH = 24 * 3600      # довше підпис Telegram не приймаємо: сторінку треба відкрити знову
BACK = 125             # за скільки днів віддаємо справи (календар гортається на 3 місяці назад)
PAID_DAYS = 45         # відправлені замовлення, за які пропонуємо записати гроші
RIVALS = 3
ID = re.compile(r"[\w:.\-]{1,120}", re.A)
NICK = re.compile(r"[a-z0-9._]{1,30}")
DAY, MONTH, YEAR = (re.compile(x) for x in (r"20\d\d-\d\d-\d\d", r"20\d\d-(?:0[1-9]|1[0-2])", r"20\d\d"))
META_TZ = ZoneInfo("America/Los_Angeles")  # години «хто в мережі» Instagram рахує за цим часом (звірено 01.01.2027: спад о 4 ранку за Києвом)
_jobs, _lock = {}, threading.Lock()


class Bad(Exception):
    """Текст побачить власниця на сторінці."""

    def __init__(self, text, code=400):
        super().__init__(text)
        self.code = code


# ================== база ==================

def setup(path=None):
    with db.conn(path) as c:
        c.execute("""CREATE TABLE IF NOT EXISTS plan (gid TEXT PRIMARY KEY, uid INTEGER, kind TEXT, id TEXT, day TEXT DEFAULT '',
            data TEXT DEFAULT '{}', updated INTEGER, gone INTEGER DEFAULT 0)""")
        c.execute("CREATE INDEX IF NOT EXISTS plan_kind ON plan (uid, kind, day)")


def merge(live, c):
    """Відновлення з копії: з двох записів лишається новіший, записи, яких у копії немає, додаються."""
    try:
        got = live.execute("SELECT * FROM plan").fetchall()
    except Exception:  # поточна база старіша за цю версію
        return
    for r in got:
        old = c.execute("SELECT updated FROM plan WHERE gid=?", (r["gid"],)).fetchone()
        if not old or old[0] < r["updated"]:
            c.execute(f"INSERT OR REPLACE INTO plan ({', '.join(r.keys())}) VALUES ({','.join('?' * len(r))})", tuple(r))


def today():
    return f"{datetime.now(config.TZ):%Y-%m-%d}"


def _pub(r):
    return {"kind": r["kind"], "id": r["id"], "day": r["day"], **json.loads(r["data"])}


def put(uid, kind, id_, day, data, new=False):
    """new=True: наявний запис (і прибраний теж) не чіпаємо."""
    with db.conn() as c:
        keep = "NOTHING" if new else "UPDATE SET day=excluded.day, data=excluded.data, updated=excluded.updated, gone=0"  # рядок лишається на своєму місці в списку
        c.execute(f"INSERT INTO plan (gid, uid, kind, id, day, data, updated, gone) VALUES (?,?,?,?,?,?,?,0) ON CONFLICT(gid) DO {keep}",
                  (f"{uid}:{kind}:{id_}", uid, kind, id_, day, json.dumps(data, ensure_ascii=False), time.time_ns() // 1000000))


def drop(uid, kind, id_):
    with db.conn() as c:
        c.execute("UPDATE plan SET gone=1, updated=? WHERE gid=?", (time.time_ns() // 1000000, f"{uid}:{kind}:{id_}"))


def rows(uid, kind, where="1=1", *a):
    with db.conn() as c:
        return [_pub(r) for r in c.execute(f"SELECT * FROM plan WHERE uid=? AND kind=? AND gone=0 AND {where} ORDER BY rowid", (uid, kind, *a)).fetchall()]


# ================== що можна записати ==================

def _text(d, name="text", top=200, need=True):
    s = " ".join(str(d.get(name) or "").split())[:top]
    if need and not s:
        raise Bad(T.PL_ERR_EMPTY)
    return s


def _int(d, name, low, high):
    v = d.get(name)
    if isinstance(v, bool) or not isinstance(v, int) or not low <= v <= high:
        raise Bad(T.PL_ERR_NUMBER)
    return v


def _day(s, rx=DAY):
    s = str(s or "")
    if not rx.fullmatch(s):
        raise Bad(T.PL_ERR_DATE)
    if rx is DAY:
        try:
            date.fromisoformat(s)
        except ValueError:
            raise Bad(T.PL_ERR_DATE)
    return s


def _pick(d, name, allowed):
    if d.get(name) not in allowed:
        raise Bad(T.PL_ERR_DATE)
    return d[name]


def checked(uid, d):
    """(вид, id, день, дані) з того, що надіслала сторінка. Зайвих полів не зберігаємо."""
    kind, id_, day = d.get("kind"), str(d.get("id") or ""), d.get("day")
    if not ID.fullmatch(id_):
        raise Bad(T.PL_ERR_DATE)
    done = bool(d.get("done"))
    if kind == "task":
        return kind, id_, _day(day), {"text": _text(d), "area": _pick(d, "area", T.PL_AREAS), "done": done, "rid": str(d.get("rid") or "")[:120]}
    if kind == "focus":
        return kind, _day(id_), id_, {"text": _text(d, need=False), "done": done}
    if kind == "routine":
        return kind, id_, "", {"text": _text(d), "area": _pick(d, "area", T.PL_AREAS)}
    if kind == "money":
        way = _pick(d, "way", T.PL_CATS)
        return kind, id_, _day(day), {"way": way, "sum": _int(d, "sum", 1, 10 ** 10), "cat": _pick(d, "cat", T.PL_CATS[way]), "note": _text(d, "note", need=False)}
    if kind == "budget":
        return kind, _day(id_, MONTH), id_, {"sum": _int(d, "sum", 0, 10 ** 10)}
    if kind == "goal":
        day = str(day or "")
        return kind, id_, _day(day, YEAR if len(day) == 4 else MONTH), {"text": _text(d), "done": done}
    if kind == "step":
        return kind, id_, "", {"text": _text(d, top=80), "net": _pick(d, "net", T.PL_NETS), "goal": _int(d, "goal", 1, 99)}
    if kind == "count":
        return kind, id_, _day(day), {"step": str(d.get("step") or "")[:120], "n": _int(d, "n", 0, 999)}
    if kind == "skip":  # за це замовлення гроші не записуємо
        return kind, id_, today(), {}
    if kind == "rival":
        nick = nick_of(id_)
        have = {r["id"] for r in rows(uid, "rival")}
        if nick not in have and len(have) >= RIVALS:
            raise Bad(T.PL_ERR_RIVALS.format(n=RIVALS))
        return kind, nick, "", {}
    raise Bad(T.PL_ERR_DATE)


def nick_of(text):
    s = re.sub(r"^(?:https?://)?(?:www\.)?instagram\.com/", "", str(text or "").strip().lower()).split("?")[0].strip("/@ ")
    if not NICK.fullmatch(s):
        raise Bad(T.PL_ERR_NICK)
    return s


# ================== що бачить сторінка ==================

def _seed(uid):
    """Перше відкриття: кілька щоденних справ і кроків просування. Прибрані потім не повертаються."""
    if db.kv("pl_seed"):
        return
    for i, (text, area) in enumerate(T.PL_SEED_ROUTINES):
        put(uid, "routine", f"seed{i}", "", {"text": text, "area": area}, new=True)
    for i, (net, text, goal) in enumerate(T.PL_SEED_STEPS):
        put(uid, "step", f"seed{i}", "", {"text": text, "net": net, "goal": goal}, new=True)
    db.kv("pl_seed", "1")


def _routines(uid, day):
    for r in rows(uid, "routine"):
        put(uid, "task", f"r-{r['id']}-{day}", day, {"text": r["text"], "area": r["area"], "done": False, "rid": r["id"]}, new=True)


def price(items):
    """Сума за речі з картки, якщо ціна кожної відома, інакше 0: краще спитати, ніж вигадати. Сторінка лише підказує її."""
    total = 0
    for name, _ in items:
        text = next((t for n, t in T.PRODUCTS.values() if n == name), "")
        m = re.search(r"<b>Ціна:</b>\s*(\d[\d ]*)грн", text)
        if not m:
            return 0
        total += int(m[1].replace(" ", ""))
    return total


def orders(uid):
    """Замовлення з карток: new чекають відправки, sent у дорозі, pay ще без записаних грошей."""
    def view(r):
        return {"key": r["key"], "id": f"{r['key']}:{r['ordered']}", "name": r["name"] or r["nick"] or T.CL_NOBODY, "what": crm.things(r["items"]),
                "city": r["city"], "note": r["note"], "day": crm.day(r["ordered"] or r["updated"])[:5], "status": r["status"], "price": price(r["items"])}
    with db.conn() as c:
        all_ = [crm._row(r) for r in c.execute("SELECT * FROM clients WHERE status IN ('new','sent','got') ORDER BY ordered, id").fetchall()]
        known = {r[0] for r in c.execute("SELECT id FROM plan WHERE uid=? AND kind IN ('money','skip') AND gone=0", (uid,)).fetchall()}
    edge = time.time() - PAID_DAYS * 86400
    months = defaultdict(int)
    for r in all_:
        if r["ordered"]:
            months[f"{datetime.fromtimestamp(r['ordered'], config.TZ):%Y-%m}"] += 1
    return {"new": [view(r) for r in all_ if r["status"] == "new"], "sent": [view(r) for r in all_ if r["status"] == "sent"],
            "pay": [view(r) for r in all_ if r["status"] in ("sent", "got") and r["ordered"] > edge and f"{r['key']}:{r['ordered']}" not in known],
            "months": months}


def _cached(key):
    return json.loads(db.kv(key) or "null")


def promo(uid):
    return {"me": _cached("pl_me"), "advice": _cached("pl_advice"), "jobs": dict(_jobs),
            "rivals": {r["id"]: _cached(f"pl_rival:{r['id']}") for r in rows(uid, "rival")}}


def state(uid):
    _seed(uid)
    day = today()
    _routines(uid, day)
    old = f"{date.fromisoformat(day) - timedelta(days=BACK):%Y-%m-%d}"
    got = rows(uid, "task", "(day>=? OR (json_extract(data,'$.done')=0 AND json_extract(data,'$.rid')=''))", old)
    for kind in ("focus", "money", "count"):
        got += rows(uid, kind, "day>=?", old)
    for kind in ("routine", "budget", "goal", "step", "rival"):
        got += rows(uid, kind)
    return {"today": day, "rows": got, "orders": orders(uid), "promo": promo(uid)}


# ================== Instagram ==================

def _hours(data):
    """Скільки підписниць у мережі щогодини за Києвом, у середньому за 30 днів."""
    by = defaultdict(list)
    for r in data:
        try:
            t = datetime.fromisoformat(r["date"]).replace(hour=int(r["dimension"]), tzinfo=META_TZ).astimezone(config.TZ)
            by[t.hour].append(float(r["metrics"]["online_followers"]))
        except (KeyError, TypeError, ValueError):
            continue
    return [round(sum(by[h]) / len(by[h])) if by[h] else 0 for h in range(24)] if by else []


def _post(p):
    m = {k: int(reklama._num(p, k)) for k in ("views", "likes", "comments", "shares", "saves")}
    return {"url": p["platformPostUrl"], "text": " ".join(str(p["post"].get("content") or "").split())[:160], "day": str(p.get("publishedAt") or "")[:10],
            "type": p["post"].get("mediaProductType"), **m}


async def read_me():
    """Цифри нашого акаунта. Без основних кидаємо помилку, без графіка чи дописів показуємо решту."""
    path, acc = "/metrics/insights", await reklama.ig_account()

    async def part(params):
        try:
            return (await reklama.call("GET", path, params={"accountId": acc, **params})).get("data") or []
        except reklama.AdError as e:
            log.warning("planer part: %s", e.name or e.code)
            return []
    main = await reklama.call("GET", path, params={"accountId": acc, "granularity": "total", "metrics": "views,profile_views,website_clicks,accounts_engaged"})
    total = ((main.get("data") or [{}])[0].get("metrics")) or {}
    days = [[r["date"], r["metrics"]["follower_count"]] for r in await part({"metrics": "follower_count", "granularity": "day"}) if (r.get("metrics") or {}).get("follower_count")]
    hours = _hours(await part({"metrics": "online_followers", "groupBy": "hour", "granularity": "day"}))
    try:
        got = await reklama.last_posts()
    except reklama.AdError:
        got = []
    best = sorted((p for p in got if reklama.score(p) > 0), key=reklama.score, reverse=True)
    return {"at": int(time.time()), "total": {k: int(v) for k, v in total.items() if isinstance(v, (int, float))}, "days": days, "hours": hours,
            "posts": len(got), "best": [_post(p) for p in best[:5]], "weak": [_post(p) for p in best[5:][-3:]]}


def _list(title="заголовок", *more):
    return {"type": "array", "items": brain._obj(**{k: {"type": "string"} for k in (title, *more)})}


def _plain(x):
    if isinstance(x, dict):
        return {k: _plain(v) for k, v in x.items()}
    if isinstance(x, list):
        return [_plain(v) for v in x[:6]]
    return posts.no_dash(str(x)).strip()[:600]


async def read_advice():
    me = _cached("pl_me")
    if not me or time.time() - me["at"] > 3 * 3600:
        me = await read_me()
        db.kv("pl_me", json.dumps(me, ensure_ascii=False))
    d = await brain._ask(config.CLAUDE_OWNER, T.PL_ADVICE_RULES, {"цифри за 30 днів": me["total"], "підписниці по днях": me["days"],
                         "в мережі за годинами (Київ)": me["hours"], "найкращі дописи": me["best"], "слабші дописи": me["weak"],
                         "що продаємо": [n for n, _ in T.PRODUCTS.values()]},
                         brain._obj(summary={"type": "string"}, steps=_list("title", "text"), ideas=_list("title", "text")), 6000, "medium", 120)
    return {"at": int(time.time()), **_plain(d)}


def _field(d, *names):
    """Zernio не описує полів чужого профілю: беремо будь-яке з відомих написань."""
    return next((d[n] for n in names if d.get(n) is not None), None)


async def read_rival(nick):
    try:
        d = await reklama.call("GET", f"/accounts/{await reklama.ig_account()}/profile-lookups", params={"username": nick, "limit": 25})
    except reklama.AdError as e:
        known = {"instagram_business_discovery_requires_facebook_login": T.PL_ERR_FACEBOOK, "instagram_profile_not_found": T.PL_ERR_NO_RIVAL}
        raise Bad(known.get(e.name, str(e)))
    p, media = d.get("profile") or {}, []
    for m in d.get("media") or []:
        media.append({"url": str(_field(m, "permalink", "url") or ""), "text": " ".join(str(_field(m, "caption", "content") or "").split())[:300],
                      "day": str(_field(m, "timestamp", "publishedAt", "createdAt") or "")[:10],
                      "likes": _field(m, "likeCount", "likesCount", "like_count", "likes"), "comments": _field(m, "commentsCount", "commentCount", "comments_count", "comments")})
    loud = [m for m in media if isinstance(m["likes"], (int, float)) or isinstance(m["comments"], (int, float))]
    for m in loud:
        m["likes"], m["comments"] = int(m["likes"] or 0), int(m["comments"] or 0)
    loud.sort(key=lambda m: m["likes"] + 3 * m["comments"], reverse=True)
    n = len(loud)
    dates = sorted(m["day"] for m in media if DAY.fullmatch(m["day"]))
    span = (date.fromisoformat(dates[-1]) - date.fromisoformat(dates[0])).days if len(dates) > 1 else 0
    out = {"at": int(time.time()), "followers": _field(p, "followersCount", "followerCount", "followers_count"), "media": _field(p, "mediaCount", "media_count"),
           "bio": str(_field(p, "biography", "bio") or "")[:300], "likes": round(sum(m["likes"] for m in loud) / n) if n else None,
           "comments": round(sum(m["comments"] for m in loud) / n, 1) if n else None, "week": round((len(dates) - 1) / span * 7, 1) if span else None, "best": loud[:5]}
    if media:  # розбір пише Claude; не вийшло: цифри однаково показуємо
        try:
            out["idea"] = _plain(await brain._ask(config.CLAUDE_OWNER, T.PL_RIVAL_RULES, {"акаунт": nick, "опис профілю": out["bio"], "найсильніші дописи": (loud or media)[:10],
                                 "що продаємо ми": [x for x, _ in T.PRODUCTS.values()]},
                                 brain._obj(summary={"type": "string"}, ideas=_list("title", "text")), 5000, "medium", 120))
        except brain.BrainError as e:
            out["idea_error"] = str(e)
    return out


def start(uid, name, nick=""):
    """Довгі запити йдуть окремо, сторінка питає, чи готово. Друге натискання, поки перше працює, нічого не запускає."""
    if name == "me":
        job, key, work = "me", "pl_me", read_me
    elif name == "advice":
        job, key, work = "advice", "pl_advice", read_advice
    elif name == "rival":
        nick = nick_of(nick)
        if nick not in {r["id"] for r in rows(uid, "rival")}:
            raise Bad(T.PL_ERR_NICK)
        job, key, work = f"rival:{nick}", f"pl_rival:{nick}", lambda: read_rival(nick)
    else:
        raise Bad(T.PL_ERR_DATE)
    with _lock:
        if _jobs.get(job) == "run":
            return
        _jobs[job] = "run"

    def run():
        try:
            db.kv(key, json.dumps(asyncio.run(work()), ensure_ascii=False))
            _jobs.pop(job, None)
        except (Bad, reklama.AdError, brain.BrainError) as e:
            _jobs[job] = re.sub(r"<[^>]+>", "", str(e)) or T.PL_ERR_DOWN
        except Exception:
            log.exception("planer %s", name)
            _jobs[job] = T.PL_ERR_DOWN
    threading.Thread(target=run, daemon=True).start()


# ================== вхід і адреси ==================

def user_of(init):
    """Номер людини з підписаних даних Telegram. Підпис не сходиться або застарів: Bad."""
    got = dict(parse_qsl(str(init or ""), keep_blank_values=True))
    sign = got.pop("hash", "")
    secret = hmac.new(b"WebAppData", config.BOT_TOKEN.encode(), hashlib.sha256).digest()
    want = hmac.new(secret, "\n".join(f"{k}={got[k]}" for k in sorted(got)).encode(), hashlib.sha256).hexdigest()
    if not config.BOT_TOKEN or not hmac.compare_digest(want.encode(), sign.encode()):
        raise Bad(T.PL_ERR_LOGIN, 403)
    try:
        fresh, uid = -300 < time.time() - int(got["auth_date"]) < FRESH, int(json.loads(got["user"])["id"])
    except (KeyError, TypeError, ValueError):
        raise Bad(T.PL_ERR_LOGIN, 403)
    if not fresh:
        raise Bad(T.PL_ERR_OLD, 403)
    return uid


def act(uid, d):
    what = d.get("act")
    if what == "state":
        return state(uid)
    if what == "promo":
        return {"promo": promo(uid)}
    if what == "put":
        kind, id_, day, data = checked(uid, d.get("row") or {})
        put(uid, kind, id_, day, data)
        return {"row": {"kind": kind, "id": id_, "day": day, **data}}
    if what == "drop":
        kind, id_ = str(d.get("kind")), str(d.get("id"))
        drop(uid, kind, id_)
        if kind == "routine":  # сьогоднішню ще не зроблену теж прибираємо
            for r in rows(uid, "task", "id=?", f"r-{id_}-{today()}"):
                if not r["done"]:
                    drop(uid, "task", r["id"])
        return {}
    if what == "order":  # лише дозволені переходи: стара сторінка не поверне «Отримала» назад
        r, to = crm.by_key(str(d.get("key"))), d.get("to")
        if not r or (r["status"], to) not in (("new", "sent"), ("sent", "new"), ("sent", "got"), ("got", "sent")):
            raise Bad(T.PL_ERR_ORDER)
        crm.put(r["id"], status=to, seen=1)
        return {"orders": orders(uid)}
    if what == "job":
        start(uid, d.get("name"), d.get("nick") or "")
        return {"promo": promo(uid)}
    raise Bad(T.PL_ERR_DATE)


def page():
    with open(os.path.join(HERE, "planer.html"), encoding="utf-8") as f:
        words = json.dumps({**T.PL_PAGE, "areas": T.PL_AREAS, "cats": T.PL_CATS, "nets": T.PL_NETS}, ensure_ascii=False).replace("<", "\\u003c")
        return f.read().replace("/*TEXTS*/null", words).encode()


def handle(method, rest, body):
    """(код, відповідь, тип) для сервера в instagram.py."""
    if rest in ("", "/") and method in ("GET", "HEAD"):
        return 200, page(), "text/html; charset=utf-8"
    if rest != "/api" or method != "POST":
        return None
    try:
        d = json.loads(body)
        if not isinstance(d, dict):
            raise ValueError
        uid = user_of(d.get("init"))
        if not config.is_main(uid):
            raise Bad(T.PL_ERR_PRIVATE, 403)
        code, out = 200, act(uid, d)
    except Bad as e:
        code, out = e.code, {"error": str(e)}
    except (ValueError, AttributeError, TypeError):
        log.exception("planer request")
        code, out = 400, {"error": T.PL_ERR_DATE}
    except Exception:
        log.exception("planer")
        code, out = 500, {"error": T.PL_ERR_DOWN}
    return code, json.dumps(out, ensure_ascii=False).encode(), "application/json"


instagram.PAGES[PREFIX] = handle


# ================== Telegram ==================

def button():
    """Кнопка, яка відкриває планер. Без адреси агента в інтернеті сторінку не відкрити."""
    return InlineKeyboardButton(T.BTN_PLANER, web_app=WebAppInfo(config.PUBLIC_URL + PREFIX)) if config.PUBLIC_URL else None


async def cmd(update, context):
    b = button()
    await posts.say(context.bot, update.effective_user.id, T.PL_OPEN if b else T.PL_NO_URL, InlineKeyboardMarkup([[b]]) if b else None)
