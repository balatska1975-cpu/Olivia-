"""Запуск реклами: /reklama_post. Готовий допис Instagram (boosts) або ролик з папки ads (messaging-ads), ціль одна: Direct.
ГОЛОВНЕ ПРО ГРОШІ:
- рекламу створює лише кнопка «✅ Так, запустити» під останнім підсумком (кнопка пам'ятає номер правки rev);
- guard() перевіряє готовий запит перед відправкою: загальна сума, до 10 USD на день, до 7 днів, дата завершення є;
- ключ Idempotency-Key записано в базу ДО запиту, повтор іде з тим самим ключем і тим самим тілом: двох реклам не буде;
- відповідь незрозуміла: статус unsure, сам агент вдруге не запускає.
Стани в таблиці ads: draft → sending → active / failed / unsure; cancelled."""
import asyncio
import json
import logging
import os
import re
import time
import uuid
from datetime import datetime, timezone

import httpx
from telegram.error import BadRequest, TelegramError
from telegram.ext import CallbackQueryHandler

import adpeople
import brain
import config
import db
import direct
import instagram
import posts
import reklama
import texts as T
from reklama import AdError

log = logging.getLogger("agent.adpost")
esc, say, kb, state = posts.esc, posts.say, posts.kb, posts.state
DAYS, USD = (1, 3, 7), (5, 7, 10)
MAX_USD, MAX_DAYS = 10, 7        # межі, вище яких агент не запустить нічого
AGES = ((22, 54), (18, 65), (25, 45), (35, 60))
RADIUS = 25                      # км навколо міста (Meta приймає від 17)
FRESH = 1800                     # стільки діє підсумок: потім дата завершення застаріває
SPARE = 2400                     # запас, щоб реклама на 1 день тривала не менше 24 годин (вимога Meta)
RESEND = 1200                    # після обриву повторюємо запит із тим самим ключем не довше 20 хвилин
CLIPS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ads")
CLIP = re.compile(r"[\w-]{1,60}\.(?:mp4|mov)", re.A)
LINK = re.compile(r"instagram\.com/(?:[\w.]+/)?(p|reel|reels|tv)/([\w-]+)", re.I)
MONEY = re.compile(r"\d\s*(?:грн|₴|uah|\$|usd|гривен|гривн)|(?<!\w)цін[аиуоі]\w*", re.I)
_active, _working = set(), {}


# ================== база ==================

def setup(path=None):
    with db.conn(path) as c:
        c.execute("""CREATE TABLE IF NOT EXISTS ads (id INTEGER PRIMARY KEY AUTOINCREMENT, owner INTEGER, rev INTEGER DEFAULT 0, status TEXT,
            spec TEXT, body TEXT DEFAULT '', ikey TEXT DEFAULT '', job TEXT DEFAULT '', ids TEXT DEFAULT '{}', usd INTEGER DEFAULT 0,
            total INTEGER DEFAULT 0, created INTEGER, sent_at INTEGER DEFAULT 0, end_at INTEGER DEFAULT 0)""")


def _row(r):
    return {**dict(r), "spec": json.loads(r["spec"]), "ids": json.loads(r["ids"] or "{}")} if r else None


def get(aid):
    with db.conn() as c:
        return _row(c.execute("SELECT * FROM ads WHERE id=?", (aid,)).fetchone())


def rows(*status):
    with db.conn() as c:
        return [_row(r) for r in c.execute(f"SELECT * FROM ads WHERE status IN ({','.join('?' * len(status))}) ORDER BY id", status).fetchall()]


def edit(a, **spec):
    """Правка чернетки. Старі кнопки, також «Так, запустити», перестають діяти."""
    a["spec"].update(spec)
    a["rev"] += 1
    with db.conn() as c:
        c.execute("UPDATE ads SET spec=?, rev=?, body='' WHERE id=? AND status='draft'", (json.dumps(a["spec"], ensure_ascii=False), a["rev"], a["id"]))


def move(aid, old, new, **f):
    """Перехід зі стану в стан рівно один раз."""
    sets = "".join(f", {k}=?" for k in f)
    with db.conn() as c:
        return c.execute(f"UPDATE ads SET status=?{sets} WHERE id=? AND status=?", (new, *f.values(), aid, old)).rowcount == 1


def running():
    """Реклами, які витрачають або можуть витрачати гроші просто зараз. Невідомий результат теж рахуємо."""
    return [a for a in rows("sending", "active", "paused", "unsure") if a["end_at"] > time.time()]


def models(conv=""):
    """Про які моделі йде реклама: для відповідей у Direct. Своїх реклам немає: список T.AD_MODELS, як і було."""
    own = adpeople.models_of(conv) if conv else []
    if own:
        return own
    ads = [a for a in running() if a["status"] == "active"]
    return list(dict.fromkeys(k for a in ads for k in a["spec"].get("models") or [])) if ads else T.AD_MODELS


# ================== ролики з папки ads ==================

def clips():
    return sorted(n for n in (os.listdir(CLIPS) if os.path.isdir(CLIPS) else []) if CLIP.fullmatch(n))


def clip_file(name):
    """Для роздачі файлів: лише ролики, які справді лежать у папці ads."""
    return os.path.join(CLIPS, name) if CLIP.fullmatch(name) and name in clips() else None


# ================== підготовка ==================

def ago(ts):
    return datetime.fromtimestamp(ts, config.TZ).strftime("%d.%m о %H:%M")


async def find_post(kind="", code="", pid=""):
    """Допис за посиланням або за номером."""
    if pid:
        d = await reklama.call("GET", "/metrics/posts", params={"platformPostId": pid, "include": "post", "metrics": "views"})
        got = [{**(x.get("post") or {}), **{k: x.get(k) for k in ("platformPostId", "platformPostUrl", "publishedAt")}} for x in d.get("data") or []]
    else:
        ask, got = {"accountId": await reklama.ig_account(), "includeZernioPosts": "true", "limit": 100}, []
        for _ in range(15):
            d = await reklama.call("GET", "/external-posts", params=ask)
            got = [x for x in d.get("data") or [] if f"/{code}/" in str(x.get("platformPostUrl") or "") + "/"]
            ask["cursor"] = (d.get("pagination") or {}).get("nextCursor")
            if got or not ask["cursor"]:
                break
    p = got[0] if got else None
    if not p or not p.get("platformPostId"):
        raise AdError(T.RK_NO_POST)
    if p.get("mediaProductType") == "STORY":
        raise AdError(T.RK_STORY)
    text = str(p.get("content") or "")
    return {"post": str(p["platformPostId"]), "url": p["platformPostUrl"], "text": text, "kind": "reel" if p.get("mediaProductType") == "REELS" else "post",
            "withheld": reklama.withheld({"post": p}), "brand": bool(reklama.BRAND.search(text)), "price": bool(reklama.PRICE.search(text))}


def new(uid, src):
    spec = {"src": src, "models": [], "text": None, "texts": [], "days": 3, "usd": 5, "ages": [22, 54], "gender": "female", "city": None, "screen": "models"}
    with db.conn() as c:
        aid = c.execute("INSERT INTO ads (owner, status, spec, created) VALUES (?, 'draft', ?, ?)", (uid, json.dumps(spec, ensure_ascii=False), int(time.time()))).lastrowid
    return get(aid)


VARIANT = {"type": "object", "properties": {"headline": {"type": "string"}, "body": {"type": "string"}}, "required": ["headline", "body"], "additionalProperties": False}


async def write_texts(a):
    """Два тексти без ціни, лише з того, що агент знає про модель."""
    s = a["spec"]
    know = "\n\n".join(f"{T.PRODUCTS[k][0]}\n{brain._flat(T.PRODUCTS[k][1])}" for k in s["models"] if k in T.PRODUCTS) or T.RK_NO_FACTS
    bad = ""
    for _ in range(2):
        d = await brain._ask(config.CLAUDE_OWNER, T.RK_WRITER, {"модель": know, "вже були, напиши інакше": [x["body"] for x in s["texts"]], **({"виправ": bad} if bad else {})},
                             brain._obj(variants={"type": "array", "items": VARIANT}), 3000, "medium", 60)
        got = [{k: posts.no_dash(str(v.get(k) or "")).strip() for k in ("headline", "body")} for v in d.get("variants") or []][:2]
        whole = "\n".join(x["headline"] + "\n" + x["body"] for x in got)
        bad = (T.RK_FIX_COUNT if len(got) < 2 or not all(x["headline"] and x["body"] for x in got) or got[0]["body"] == got[1]["body"] else
               T.RK_FIX_PRICE if MONEY.search(whole) else T.RK_FIX_BRAND if reklama.BRAND.search(whole) else
               T.RK_FIX_ODD if brain.odd(whole, posts.esc(know)) else T.RK_FIX_LONG if any(len(x["headline"]) > 40 or len(x["body"]) > 600 for x in got) else "")
        if not bad:
            return got
        log.warning("texts: %s", bad)
    raise AdError(T.RK_NO_TEXTS)


# ================== запит до Meta ==================

def end_of(days, now):
    """Дата завершення, з округленням до 10 хвилин угору."""
    return -int(-(now + days * 86400 + SPARE) // 600) * 600


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def body_of(a, end, ig, check=False):
    s, total = a["spec"], a["spec"]["usd"] * a["spec"]["days"]
    who = {"ageMin": s["ages"][0], "ageMax": s["ages"][1], "gender": s["gender"], "placements": {"publisherPlatforms": ["instagram"]}}
    if s.get("crowd"):
        who["audienceExclude" if s["crowd"] == "new" else "audienceInclude"] = [s["aud"]["id"]]
    who.update({"cities": [{"key": s["city"]["key"], "radius": RADIUS, "distance_unit": "kilometer"}]} if s["city"] else {"countries": ["UA"]})
    base = {"name": f"Olivia #{a['id']} {datetime.fromtimestamp(a['created'], config.TZ):%d.%m.%Y}", "instagramAccountId": ig, "status": "ACTIVE"}
    if s["src"].get("post"):
        return {**base, "platformPostId": s["src"]["post"], "goal": "engagement", "callToAction": "INSTAGRAM_MESSAGE",
                "budget": {"amount": total, "type": "lifetime"}, "schedule": {"endDate": iso(end)}, "targeting": who}
    text = s["texts"][s["text"]]
    # Новий ролик Meta без завантаження не перевіряє: для перевірки підставляємо фото моделі, усе інше справжнє
    media = {"imageUrl": s["probe"]} if check else {"video": {"url": f"{config.PUBLIC_URL}/ads/{s['src']['clip']}"}}
    return {**base, "destinations": ["instagram"], "headline": text["headline"], "body": text["body"], **media,
            "budgetAmount": total, "budgetType": "lifetime", "currency": reklama.CURRENCY, "endDate": iso(end), **who}


def guard(a, body, now):
    """Останній запобіжник: дивиться на те, що справді піде в Meta, а не на кнопки."""
    s = a["spec"]
    amount, kind = (body["budget"]["amount"], body["budget"]["type"]) if "budget" in body else (body["budgetAmount"], body["budgetType"])
    end = datetime.fromisoformat((body.get("schedule") or body)["endDate"].replace("Z", "+00:00")).timestamp()
    ok = (kind == "lifetime" and s["days"] in DAYS and s["usd"] in USD and s["usd"] <= MAX_USD and s["days"] <= MAX_DAYS
          and amount == s["usd"] * s["days"] <= MAX_USD * MAX_DAYS and s["days"] * 86400 <= end - now <= s["days"] * 86400 + 2 * SPARE
          and 18 <= s["ages"][0] <= s["ages"][1] <= 65)
    if not ok:
        log.error("guard: %s", body)
        raise AdError(T.RK_LIMIT)
    room(a)


def room(a):
    """Чи вміщається ця реклама в денний ліміт поруч із тими, що йдуть. Ті, що на паузі, грошей не витрачають: їх перевіримо перед продовженням."""
    s = a["spec"]
    others = [x for x in running() if x["id"] != a["id"] and x["status"] != "paused"]
    if any(all(x["spec"]["src"].get(k) == s["src"].get(k) for k in ("post", "clip")) and {x["spec"].get("crowd"), s.get("crowd")} != {"new", "again"} for x in others):
        raise AdError(T.RK_TWICE)  # той самий допис двічі можна лише різним людям: новим і тим, хто вже взаємодіяв
    busy = sum(x["usd"] for x in others)
    if busy + s["usd"] > MAX_USD:
        raise AdError(T.RK_LIMIT_DAY.format(busy=busy, usd=s["usd"], max=MAX_USD))


async def live(a):
    """Що з рекламою просто зараз: active, paused або інший стан Meta."""
    d = await reklama.call("GET", f"/ads/{a['ids'].get('platformAdId')}/live-status")
    if not d.get("statusReadAt"):
        raise AdError(T.RC_NO_LIVE)
    if str(d.get("platformCampaignStatus") or "").upper() == "PAUSED" or d.get("status") == "paused":
        return "paused"
    if "rejected" in (d.get("status"), d.get("reviewStatus")):
        return "rejected"
    return "active" if d.get("status") in ("active", "pending_review") else str(d.get("status") or "unknown")


async def sync():
    """Паузу могли поставити чи зняти в Ads Manager: звіряємо, перш ніж рахувати денний ліміт."""
    for a in running():
        if a["status"] not in ("active", "paused") or a["spec"].get("pend"):
            continue
        try:
            now = await live(a)
        except AdError:
            if a["status"] == "paused":  # не знаємо, чи вона не витрачає гроші
                raise
            continue
        if now in ("active", "paused") and now != a["status"]:
            move(a["id"], a["status"], now)


AUD_DAYS = 365


async def crowd_id(path, by, ig):
    """Група людей у Meta, які взаємодіяли з нашим Instagram за рік. Створюємо один раз, грошей це не коштує."""
    ask = {**by, "type": "meta_engagement", "limit": 100}
    for _ in range(10):
        d = await reklama.call("GET", path + "/audiences", params=ask)
        got = next((x for x in d.get("data") or [] if x.get("name") == T.RK_AUD_NAME and x.get("platformAudienceId")), None)
        if got:
            return {"id": str(got["platformAudienceId"]), "size": got.get("size") or 0, "new": False}
        ask["cursor"] = (d.get("pagination") or {}).get("nextCursor")
        if not ask["cursor"]:
            break
    key = db.kv("adp_aud") or str(uuid.uuid4())
    db.kv("adp_aud", key)  # повтор після обриву другої групи не створить
    d = await reklama.call("POST", path + "/audiences", {"type": "meta_engagement", "name": T.RK_AUD_NAME, "engagementSource": "instagram", "sourceId": ig, "retentionDays": AUD_DAYS}, by, key)
    if not d.get("platformAudienceId"):
        raise AdError(T.RK_NO_AUD)
    db.kv("adp_aud", "")
    return {"id": str(d["platformAudienceId"]), "size": 0, "new": True}


async def cabinet():
    """(шлях кабінету, параметри, номер нашого Instagram). Перевіряє, що кабінет наш, валюта USD і Meta приймає рекламу."""
    _, conn, cab = await reklama._connection()
    if not cab:
        raise AdError(T.RK_NOT_READY)
    if cab.get("currency") != reklama.CURRENCY:
        raise AdError(T.RK_CURRENCY)
    path, by = f"/ad-accounts/{cab['id']}", {"connectionId": conn}
    who = await reklama.call("GET", path + "/instagram-identities", params=by)
    ig = next((x["igUserId"] for x in who.get("accounts") or [] if str(x.get("username") or "").lower() == T.IG_NAME and not x.get("isPageBacked")), None)
    if not ig:
        raise AdError(T.RK_NOT_READY)
    return path, by, ig


def kind_of(a):
    return "boosts" if a["spec"]["src"].get("post") else "messaging-ads"


async def check(a):
    """Пробна перевірка в Meta: нічого не створює. Повертає (тіло запиту, дата завершення, шлях, параметри)."""
    now = time.time()
    end = end_of(a["spec"]["days"], now)
    path, by, ig = await cabinet()
    if not (await reklama.call("GET", path + "/health", params=by)).get("ready"):
        raise AdError(T.RK_NOT_READY)
    if a["spec"]["src"].get("clip"):
        await clip_ready(a)
    await sync()
    if a["spec"].get("crowd"):
        a["spec"]["aud"] = await crowd_id(path, by, ig)
    body = body_of(a, end, ig)
    guard(a, body, now)
    await reklama.call("POST", f"{path}/{kind_of(a)}/validations", body_of(a, end, ig, check=True), by)
    return body, end, path, by


async def clip_ready(a):
    """Чи забере Meta ролик за адресою агента, і яке фото моделі взяти для пробної перевірки."""
    if not config.PUBLIC_URL:
        raise AdError(T.IG_NO_URL)
    files = [f for k in a["spec"]["models"] for f in instagram.model_photos(k)] or list(instagram.model_files().values())
    a["spec"]["probe"] = f"{config.PUBLIC_URL}/foto/{os.path.basename(files[0])}"
    try:
        async with httpx.AsyncClient(timeout=20) as c:
            ok = (await c.head(f"{config.PUBLIC_URL}/ads/{a['spec']['src']['clip']}")).status_code == 200
    except httpx.HTTPError:
        ok = False
    if not ok:
        raise AdError(T.RK_CLIP_DEAD)


# ================== екрани ==================

def names(a):
    return ", ".join(T.PRODUCTS[k][0] for k in a["spec"]["models"] if k in T.PRODUCTS) or T.RK_ANY_MODEL


def who_text(s):
    return T.RK_WHO.format(gender=T.RK_GENDER[s["gender"]], a=s["ages"][0], b=s["ages"][1], geo=T.RK_CITY.format(city=esc(s["city"]["name"]), km=RADIUS) if s["city"] else T.RK_UA) + T.RK_CROWD[s.get("crowd") or ""]


def what_text(a):
    src = a["spec"]["src"]
    return T.RK_WHAT_CLIP.format(name=esc(src["clip"])) if src.get("clip") else T.RK_WHAT_POST.format(kind=T.RK_KIND[src["kind"]], url=esc(src["url"]))


def notes(a):
    s, src = a["spec"], a["spec"]["src"]
    out = [T.AD_NOTE_MUSIC] if src.get("withheld") else [T.RK_NOTE_MUSIC]
    if src.get("brand") or set(s["models"]) & set(T.AD_BRANDS):
        out.append(T.AD_NOTE_BRAND)
    if src.get("price"):
        out.append(T.AD_NOTE_PRICE)
    if s["days"] == 1:
        out.append(T.RK_NOTE_DAY)
    aud = s.get("aud") if s.get("crowd") else None
    if aud and (aud["new"] or not aud["size"]):
        out.append(T.RK_NOTE_AUD_NEW)
    elif aud and s["crowd"] == "again":
        out.append(T.RK_NOTE_AUD_SMALL if aud["size"] <= 1000 else T.RK_NOTE_AUD.format(n=aud["size"]))
    return "\n".join(out)


def view(a):
    """Текст і кнопки поточного екрана."""
    s, i = a["spec"], a["id"]

    def b(text, act, arg=""):
        return text, f"rk:{act}:{i}:{a['rev']}:{arg}"
    stop = [b(T.BTN_RK_STOP, "no")]
    if s["screen"] == "models":
        keys = [b(("✅ " if k in s["models"] else "") + p[0], "m", k) for k, p in T.PRODUCTS.items()]
        return (T.RK_MODELS.format(what=what_text(a)), kb([keys[n:n + 2] for n in range(0, len(keys), 2)] + [[b(T.BTN_RK_NEXT if s["models"] else T.BTN_RK_ANY, "mok")], stop]))
    if s["screen"] == "texts":
        return (T.RK_TEXTS + "\n\n" + "\n\n".join(f"<b>{n}. {esc(x['headline'])}</b>\n{esc(x['body'])}" for n, x in enumerate(s["texts"], 1)),
                kb([[b(T.BTN_RK_TEXT.format(n=n + 1), "t", n) for n in range(len(s["texts"]))], [b(T.BTN_RK_MORE, "more")], stop]))
    if s["screen"] == "who":
        ages = [b(("✅ " if list(x) == s["ages"] else "") + f"{x[0]}-{x[1]}", "age", f"{x[0]}-{x[1]}") for x in AGES]
        return (T.RK_WHO_EDIT.format(who=who_text(s)), kb([ages[:2], ages[2:], [b(T.BTN_RK_AGE, "agein")],
                [b(("✅ " if s["gender"] == g else "") + T.RK_GENDER_BTN[g], "g", g) for g in ("female", "all")],
                [b(("" if s["city"] else "✅ ") + T.RK_UA, "ua"), b(("✅ " + s["city"]["name"][:20]) if s["city"] else T.BTN_RK_CITY, "cityin")], [b(("✅ " if (s.get("crowd") or "") == c else "") + t, "crowd", c) for c, t in T.RK_CROWD_BTN.items()], [b(T.BTN_RK_BACK, "set")]]))
    return (T.RK_CARD.format(what=what_text(a), models=esc(names(a)), who=who_text(s), days=T.RK_DAYS[s["days"]], usd=s["usd"], total=s["usd"] * s["days"]),
            kb([[b(("✅ " if s["days"] == d else "") + T.RK_DAYS[d], "d", d) for d in DAYS], [b(("✅ " if s["usd"] == u else "") + f"${u} на день", "u", u) for u in USD],
                [b(T.BTN_RK_WHO, "who")], [b(T.BTN_RK_CHECK, "check")], stop]))


def summary(a, end):
    s = a["spec"]
    text = T.RK_BODY.format(head=esc(s["texts"][s["text"]]["headline"]), text=esc(s["texts"][s["text"]]["body"])) if s["src"].get("clip") else T.RK_BODY_POST
    return (T.RK_SUM.format(what=what_text(a), models=esc(names(a)), text=text, who=who_text(s), days=T.RK_DAYS[s["days"]], usd=s["usd"], total=s["usd"] * s["days"],
                            end=ago(end), checked=T.RK_CHECKED_CLIP if s["src"].get("clip") else T.RK_CHECKED, notes=notes(a)),
            kb([[(T.BTN_RK_GO.format(total=s["usd"] * s["days"]), f"rk:go:{a['id']}:{a['rev']}:")], [(T.BTN_RK_EDIT, f"rk:set:{a['id']}:{a['rev']}:"), (T.BTN_RK_STOP, f"rk:no:{a['id']}:{a['rev']}:")]]))


async def paint(q, a):
    text, markup = view(a)
    try:
        await q.edit_message_text(text, parse_mode=posts.HTML, reply_markup=markup, disable_web_page_preview=True)
    except BadRequest as e:
        if "not modified" not in str(e).lower():
            raise


# ================== команда і тексти власниці ==================

def task(context, uid, name, coro):
    """Довга дія окремо. Та сама дія вдруге, поки триває перша, не починається."""
    if name in _working:
        coro.close()
        return False
    _working[name] = True

    async def go():
        try:
            await coro
        except (AdError, brain.BrainError) as e:
            await say(context.bot, uid, T.RK_FAIL.format(why=e))
        except Exception as e:
            log.exception("adpost")
            await say(context.bot, uid, T.RK_FAIL.format(why=esc(instagram._safe(e)[:150]) or T.IG_WHY_UNKNOWN))
        finally:
            _working.pop(name, None)
    context.application.create_task(go())
    return True


async def cmd(update, context):
    uid, text = update.effective_user.id, update.message.text or ""
    m = LINK.search(text)
    if m:
        return start_link(context, uid, m)
    if len(text.split()) > 1:
        return await say(context.bot, uid, T.RK_BAD_LINK)
    state(uid, "ad:link")
    got = clips()
    await say(context.bot, uid, T.RK_START + "\n\n" + (T.RK_CLIPS if got else T.RK_NO_CLIPS), kb([[(f"🎬 {n}", f"rk:clip:{i}:0:{n[:30]}")] for i, n in enumerate(got[:20])]) if got else None)


def start_link(context, uid, m):
    state(uid, "")

    async def go():
        await say(context.bot, uid, T.RK_FINDING)
        await begin(context.bot, uid, await find_post(m[1], m[2]))
    task(context, uid, f"find:{uid}", go())


async def begin(bot, uid, src):
    text, markup = view(new(uid, src))
    await say(bot, uid, text, markup)


async def on_text(context, uid, text):
    """Посилання, вік чи місто для реклами. False: текст не про це, агент обробить його як завжди."""
    st = state(uid)
    if not st.startswith("ad:"):
        return False
    what, _, arg = st[3:].partition(":")
    a = get(int(arg)) if arg.isdigit() else None
    fresh = what == "sum" and a and a["status"] == "draft" and time.time() - a["spec"].get("checked", 0) < FRESH
    if posts.PLUS.fullmatch(text) and (what != "sum" or fresh):  # «+» рекламу не запускає і старого поста не публікує
        if what != "sum":
            state(uid, "")
        await say(context.bot, uid, T.RK_PLUS)
        return True
    if what == "link":
        m = LINK.search(text)
        if m:
            start_link(context, uid, m)
            return True
        state(uid, "")
        if "instagram.com" in text.lower():
            await say(context.bot, uid, T.RK_BAD_LINK)
            return True
        return False
    if fresh:
        return False
    if what == "sum" or not a or a["status"] != "draft":
        state(uid, "")
        return False
    if what == "age":
        m = re.fullmatch(r"\s*(?:від\s+)?(\d\d)\s*(?:[-–—]|до)\s*(\d\d)\s*(?:років)?\s*", text)
        if m and 18 <= int(m[1]) < int(m[2]) <= 65:
            state(uid, "")
            edit(a, ages=[int(m[1]), int(m[2])], screen="who")
            await say(context.bot, uid, *view(a))
            return True
        if len(text) <= 20:
            await say(context.bot, uid, T.RK_AGE_BAD)
            return True
    if what == "city" and len(text) <= 40 and not re.search(r"[\d:/]", text) and not posts.PUB.match(text) and not brain.TASK.match(text):
        state(uid, "")
        task(context, uid, f"city:{uid}", find_city(context.bot, uid, a, text.strip()))
        return True
    state(uid, "")
    return False


async def find_city(bot, uid, a, text):
    path, by, _ = await cabinet()
    d = await reklama.call("GET", path + "/targeting/search", params={**by, "q": text, "dimension": "geo", "geoType": "city", "countryCode": "UA", "locale": "uk", "limit": 6})
    got = [x for x in d.get("results") or [] if isinstance(x, dict) and x.get("id") and x.get("name") and x.get("countryCode") in (None, "UA")][:6]
    if not got:
        raise AdError(T.RK_NO_CITY.format(city=esc(text)))
    a = get(a["id"])
    if a["status"] != "draft":
        return
    edit(a, found={str(x["id"]): str(x["name"]) for x in got})
    place = {str(x["id"]): " / ".join(str(p) for p in (x.get("path") or []))[:30] if isinstance(x.get("path"), list) else "" for x in got}
    await say(bot, uid, T.RK_CITY_PICK, kb([[(f"{x['name']}"[:30] + (f" ({place[str(x['id'])]})" if place[str(x["id"])] else ""), f"rk:city:{a['id']}:{a['rev']}:{x['id']}")] for x in got]
                                           + [[(T.BTN_RK_BACK, f"rk:who:{a['id']}:{a['rev']}:")]]))


# ================== кнопки ==================

async def on_button(update, context):
    q = update.callback_query
    uid, bot = q.from_user.id, context.bot
    if not config.is_main(uid):
        return await q.answer()
    act, _, rest = q.data[3:].partition(":")
    if act == "post":  # кнопка під /reklama_idei
        await q.answer()

        async def go():
            await begin(bot, uid, await find_post(pid=rest))
        return task(context, uid, f"find:{uid}", go())
    aid, rev, arg = (rest.split(":", 2) + ["", ""])[:3]
    if act == "clip":
        name = next((n for i, n in enumerate(clips()) if n[:30] == arg and str(i) == aid), None)
        await q.answer("" if name else T.RK_OLD)
        if name:
            state(uid, "")
            await begin(bot, uid, {"clip": name})
        return
    a = get(int(aid)) if aid.isdigit() else None
    if act == "gone":  # невідомий результат: власниця перевірила, реклами немає
        ok = bool(a) and move(a["id"], "unsure", "failed")
        await q.answer()
        return await q.edit_message_text(T.RK_GONE if ok else T.RK_OLD)
    if not a or a["status"] != "draft" or str(a["rev"]) != rev:
        return await q.answer(T.RK_OLD, show_alert=True)
    if f"ad:{aid}" in _working:
        return await q.answer(T.RK_WAIT)
    if act == "go":
        return await launch(q, context, a)
    await q.answer()
    s = a["spec"]
    if act == "no":
        state(uid, "")
        move(a["id"], "draft", "cancelled")
        return await q.edit_message_text(T.RK_CANCELLED)
    if act == "check":
        await q.edit_message_reply_markup(None)
        return task(context, uid, f"ad:{aid}", prepare(bot, uid, a))
    if act in ("mok", "more") and s["src"].get("clip"):
        await q.edit_message_reply_markup(None)
        return task(context, uid, f"ad:{aid}", texts(bot, uid, a))
    if act in ("agein", "cityin"):
        state(uid, f"ad:{act[:-2]}:{aid}")
        return await say(bot, uid, T.RK_AGE_ASK if act == "agein" else T.RK_CITY_ASK)
    state(uid, "")
    if act == "m" and arg in T.PRODUCTS:
        edit(a, models=[k for k in s["models"] if k != arg] if arg in s["models"] else s["models"] + [arg])
    elif act == "mok" or act == "set":
        edit(a, screen="set")
    elif act == "t" and arg.isdigit() and int(arg) < len(s["texts"]):
        edit(a, text=int(arg), screen="set")
    elif act == "d" and int(arg) in DAYS:
        edit(a, days=int(arg))
    elif act == "u" and int(arg) in USD:
        edit(a, usd=int(arg))
    elif act == "who":
        edit(a, screen="who")
    elif act == "age":
        edit(a, ages=[int(x) for x in arg.split("-")])
    elif act == "g" and arg in T.RK_GENDER:
        edit(a, gender=arg)
    elif act == "crowd" and arg in T.RK_CROWD:
        edit(a, crowd=arg)
    elif act == "ua":
        edit(a, city=None)
    elif act == "city" and arg in (s.get("found") or {}):
        edit(a, city={"key": arg, "name": s["found"][arg]}, screen="who")
    await paint(q, a)


async def texts(bot, uid, a):
    await say(bot, uid, T.RK_WRITING)
    try:
        got = await write_texts(a)
    except (AdError, brain.BrainError) as e:
        edit(a)
        text, markup = view(a)
        await say(bot, uid, T.RK_FAIL.format(why=e))
        return await say(bot, uid, text, markup)
    edit(a, texts=got, text=None, screen="texts")
    await say(bot, uid, *view(a))


async def prepare(bot, uid, a):
    """Пробна перевірка в Meta і підсумок з кнопкою запуску."""
    await say(bot, uid, T.RK_CHECKING)
    try:
        body, end, path, by = await check(a)
    except AdError as e:
        edit(a, screen="set")
        await say(bot, uid, T.RK_CHECK_BAD.format(why=plain_why(e)))
        return await say(bot, uid, *view(a))
    edit(a, checked=int(time.time()), path=path, by=by, end=end)
    with db.conn() as c:
        c.execute("UPDATE ads SET body=? WHERE id=? AND rev=? AND status='draft'", (json.dumps(body, ensure_ascii=False), a["id"], a["rev"]))
    state(uid, f"ad:sum:{a['id']}")
    await say(bot, uid, *summary(a, end))


HARD = (("post_not_boostable|boost.*eligib|cannot be (?:promoted|boosted)|copyright|music|2875030", "RK_WHY_POST"), ("minimum|too low|budget", "RK_WHY_BUDGET"),
        ("payment|billing|funding", "RK_WHY_PAYMENT"), ("audience|targeting", "RK_WHY_AUDIENCE"), ("policy|policies|violat", "RK_WHY_POLICY"),
        ("ads_allowance_exceeded", "RK_WHY_ALLOW"))


def plain_why(e):
    """Відмову Meta пояснюємо простими словами, а її власні слова лишаємо поруч."""
    text = f"{getattr(e, 'name', '')} {e}"
    if getattr(e, "code", 0) in (400, 403, 422):
        for rx, name in HARD:
            if re.search(rx, text, re.I):
                return f"{getattr(T, name)}\n{e}"
    return str(e)


# ================== запуск ==================

async def launch(q, context, a):
    uid, now = q.from_user.id, time.time()
    if not a["body"] or now - a["spec"].get("checked", 0) > FRESH:
        await q.answer()
        await q.edit_message_reply_markup(None)
        return task(context, uid, f"ad:{a['id']}", prepare(context.bot, uid, a))
    try:
        guard(a, json.loads(a["body"]), now)
    except AdError as e:
        await q.answer()
        return await say(context.bot, uid, T.RK_FAIL.format(why=e))
    # Від цього рядка вдруге запустити цю рекламу неможливо: стан змінюється один раз, ключ уже в базі
    if not move(a["id"], "draft", "sending", ikey=str(uuid.uuid4()), sent_at=int(now), end_at=a["spec"]["end"], usd=a["spec"]["usd"], total=a["spec"]["usd"] * a["spec"]["days"]):
        return await q.answer(T.RK_OLD, show_alert=True)
    state(uid, "")
    await q.answer()
    try:
        await q.edit_message_reply_markup(None)
        await say(context.bot, uid, T.RK_SENDING)
    except TelegramError as e:
        log.warning("launch: %s", e)
    context.application.create_task(drive(context.bot, a["id"]))


async def drive(bot, aid):
    """Доводить запуск до кінця. Можна викликати скільки завгодно разів: другої реклами не буде."""
    if aid in _active:
        return
    _active.add(aid)
    try:
        a = get(aid)
        if a["status"] == "sending" and not a["job"]:
            a = await send(bot, a)
        for i in range(40):
            if not a or a["status"] != "sending" or await follow(bot, a):
                return
            await asyncio.sleep(5)
    except Exception:
        log.exception("drive")  # перевірка раз на хвилину (job) продовжить
    finally:
        _active.discard(aid)


async def send(bot, a):
    """Запит на створення. Повертає рядок із номером завдання або None, коли все вже вирішилось."""
    s, sure = a["spec"], time.time() - a["sent_at"] < 10  # sure: ще жодного разу не було так, що запит міг пройти без нашого відома
    for i in range(4):
        if time.time() - a["sent_at"] > RESEND:
            break
        try:
            code, d = await instagram.call("POST", f"{s['path']}/{kind_of(a)}", json.loads(a["body"]), s["by"], a["ikey"], timeout=60, base=direct.API)
        except httpx.HTTPError as e:  # відповіді немає: повторюємо з тим самим ключем
            log.warning("launch %s: %s", a["id"], type(e).__name__)
            sure = False
            await asyncio.sleep(5 * (i + 1))
            continue
        if code < 300 and d.get("id"):
            with db.conn() as c:
                c.execute("UPDATE ads SET job=? WHERE id=?", (str(d["id"]), a["id"]))
            return get(a["id"])
        e = reklama._why(code, d)
        if code == 429 or e.name == "idempotency_conflict":
            await asyncio.sleep(15 * (i + 1))
            continue
        if 400 <= code < 500:  # відмова одразу: нічого не створено
            await finish(bot, a, "failed", T.RK_REFUSED.format(why=plain_why(e)))
            return None
        sure = False
        break  # 5xx: реклама могла створитися, вдруге не пробуємо
    else:
        if sure:  # Zernio щоразу казав «зачекайте»: нічого не створено
            await finish(bot, a, "failed", T.RK_REFUSED.format(why=T.IG_WHY_BUSY))
            return None
    await finish(bot, a, "unsure")
    return None


async def follow(bot, a):
    """Чим закінчилось завдання в Zernio. True: уже відомо."""
    try:
        d = await reklama.call("GET", f"/jobs/{a['job']}")
    except AdError as e:
        if e.code == 404 or time.time() - a["sent_at"] > 2 * 3600:
            await finish(bot, a, "unsure")
            return True
        return False
    if d.get("status") == "succeeded":
        r = d.get("result") or {}
        ad = (r.get("ads") or [{}])[0]
        ids = {**{k: r.get(k) for k in ("campaignId", "platformCampaignId", "adSetId", "platformAdSetId")}, "adId": ad.get("adId"), "platformAdId": ad.get("platformAdId")}
        with db.conn() as c:
            c.execute("UPDATE ads SET ids=? WHERE id=?", (json.dumps(ids), a["id"]))
        await finish(bot, a, "active")
        return True
    if d.get("status") == "failed":
        e = (d.get("errors") or [{}])[0]
        more = e.get("details") or {}
        left = more.get("unconfirmedWrite") or any(x.get("cleanup") == "left_behind" and x.get("type") in ("campaign", "adset", "ad") for x in more.get("createdObjects") or [])
        if e.get("code") in ("outcome_unknown", "job_abandoned", "idempotency_conflict") or left:
            await finish(bot, a, "unsure")
        else:
            await finish(bot, a, "failed", T.RK_REFUSED.format(why=plain_why(reklama._why(400, {"error": e}))))
        return True
    if time.time() - a["sent_at"] > 2 * 3600:
        await finish(bot, a, "unsure")
        return True
    return False


async def finish(bot, a, status, text=""):
    if not move(a["id"], "sending", status):
        return
    name, markup = json.loads(a["body"])["name"], None
    if status == "active":
        text = T.RK_DONE.format(total=a["total"], end=ago(a["end_at"]), name=esc(name), models=esc(names(a)))
        markup = kb([[(T.BTN_RC.format(n=a["id"]), f"rc:card:{a['id']}")]])
    elif status == "unsure":
        text, markup = T.RK_UNSURE.format(name=esc(name)), kb([[(T.BTN_RK_GONE, f"rk:gone:{a['id']}:0:")]])
    try:
        await say(bot, a["owner"], text, markup)
    except TelegramError as e:
        log.warning("finish: %s", e)


async def job(context):
    """Після перезапуску чи обриву доводимо почате."""
    for a in rows("sending"):
        if a["id"] not in _active:
            context.application.create_task(drive(context.bot, a["id"]))


def add_handlers(app):
    instagram.FILES["/ads/"] = clip_file
    direct.ad_models = models
    app.add_handler(CallbackQueryHandler(on_button, pattern=r"^rk:"))
    app.job_queue.run_repeating(job, interval=60, first=40, job_kwargs={"max_instances": 1, "coalesce": True, "misfire_grace_time": 60})
