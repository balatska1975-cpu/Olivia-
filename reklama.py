"""Реклама в Instagram і Facebook через Zernio (API v2), той самий ключ ZERNIO_API_KEY. Команди лише для головної власниці.
Кабінет рівно один (AD_ACCOUNT), інших агент не читає й не чіпає.
/reklama_test і /reklama_idei тільки читають: нічого не створюють, не змінюють і не витрачають."""
import logging
import re
import time

import httpx

import direct
import instagram
import posts
import texts as T

log = logging.getLogger("agent.reklama")
esc = posts.esc
AD_ACCOUNT = "act_1134999532598961"   # єдиний рекламний кабінет, з яким працює агент
CURRENCY = "USD"
NEED = {"ads_management", "ads_read"}  # дозволи Meta, без яких рекламою не керувати
_busy = {}
people_check = None  # adpeople.py: чи передає Zernio позначку «прийшла з реклами»


class AdError(Exception):
    """Текст уже зрозумілий власниці: що сталося і що робити."""

    def __init__(self, text, code=0, name=""):
        super().__init__(text)
        self.code, self.name = code, name


# ================== Zernio ==================

WHY = {"insufficient_permissions": T.AD_WHY_KEY, "ads_addon_required": T.AD_WHY_PLAN, "payment_required": T.AD_WHY_PAY,
       "ads_connection_read_only": T.AD_WHY_READONLY, "ad_account_not_selected": T.AD_WHY_SELECT, "reconnect_required": T.AD_WHY_RECONNECT,
       "account_not_found": T.AD_WHY_RECONNECT, "ads_connection_required": T.AD_WHY_RECONNECT, "linked_account_required": T.AD_WHY_RECONNECT,
       "account_parked": T.AD_WHY_PARKED, "resource_not_found": T.AD_WHY_NO_CABINET, "invalid_credentials": T.IG_BAD_KEY,
       "custom_audience_terms_not_accepted": T.AD_WHY_TERMS.format(id=AD_ACCOUNT.removeprefix("act_"))}


def _why(code, d):
    e = d.get("error") if isinstance(d.get("error"), dict) else {}
    name, text = str(e.get("code") or ""), instagram._safe(e.get("message") or d.get("error"))
    log.warning("reklama: %s %s %s", code, name, text[:200])
    if name in WHY:
        why = WHY[name]
    elif code == 429:
        why = T.IG_WHY_BUSY
    elif code >= 500:
        why = T.IG_WHY_ZERNIO
    elif name != "platform_api_error" and code in (401, 402):
        why = T.IG_BAD_KEY if code == 401 else T.AD_WHY_PAY
    else:
        why = T.AD_WHY_OTHER.format(err=esc(text[:200])) if text else T.IG_WHY_UNKNOWN
    return AdError(why, code, name)


async def call(method, path, body=None, params=None, key=""):
    try:
        code, d = await instagram.call(method, path, body, params, key, timeout=60, base=direct.API)
    except instagram.IGError as e:  # немає ключа
        raise AdError(str(e))
    except httpx.HTTPError as e:
        log.warning("reklama %s: %s", path, type(e).__name__)
        raise AdError(T.IG_WHY_ZERNIO)
    if code >= 400:
        raise _why(code, d)
    return d


# ================== /reklama_test ==================

def _link(fix):
    url = str((fix or {}).get("url") or "")
    return f' <a href="{esc(url).replace(chr(34), "%22")}">{T.AD_FIX_LINK}</a>' if url.startswith("https://") else ""


def _fact(c):
    """Перевірка Meta одним рядком: ✅, ⚠️ або ❌, пояснення й посилання, де виправити."""
    name = T.AD_CHECKS.get(c.get("id") or c.get("check"), "")
    status = c.get("status", "error")
    if status == "ok":
        return T.AD_ACTIVE if c.get("id") == "account_status" else f"✅ {name}"
    if status not in ("warning", "error", "missing"):
        return f"❓ {name}: {T.AD_MANUAL}"
    said = " ".join(str(x) for x in (c.get("message"), c.get("hint")) if x)
    return f"{'⚠️' if status == 'warning' else '❌'} {name}. {T.AD_META_SAYS.format(err=esc(instagram._safe(said)[:300]))}{_link(c.get('fix'))}"


def _card(pay, money, error):
    """Картка: спершу відмова Meta, потім назва картки, і лише як немає ні того, ні того: «перевірити вручну»."""
    if pay.get("status") in ("warning", "error", "missing"):
        return _fact(pay)
    src = (money or {}).get("fundingSource") or {}
    if src.get("displayString"):
        return T.AD_CARD_OK.format(card=esc(src["displayString"]))
    if pay.get("status") == "ok":
        return T.AD_CARD_SOME
    return T.AD_CARD_MANUAL + (T.AD_BECAUSE.format(why=error) if error else "")


async def _connection():
    """Підключення реклами (metaads), через яке видно саме наш кабінет, і сам кабінет: (рядки звіту, id, кабінет)."""
    d = await call("GET", "/accounts", params={"platform": "metaads", "include": "permissions", "limit": 100})
    accs = [a for a in d.get("data") or [] if a.get("platform") == "metaads"]
    out = [T.AD_KEY_OK]
    if not accs:
        return out + [T.AD_NO_META], "", None
    cab, acc, error = None, accs[0], None
    for a in accs:
        try:
            got = await call("GET", "/ad-accounts", params={"connectionId": a["id"], "adAccountId": AD_ACCOUNT})
        except AdError as e:
            error = error or e
            continue
        error = None
        cab = next((x for x in got.get("data") or [] if x.get("platformAdAccountId") == AD_ACCOUNT), None)
        if cab:
            acc = a
            break
    if error and not cab:
        return out + [T.AD_ACCESS_BAD.format(why=error)], "", None
    out.append(T.AD_ACCESS_OK)
    if acc.get("status") != "connected" or acc.get("needsReconnection"):
        out.append(T.AD_META_BAD)
    else:
        miss = NEED - set(acc.get("permissions") or [])
        out.append(T.AD_META_OK if not miss else T.AD_META_PERMS.format(list=", ".join(sorted(miss))) if acc.get("permissions") else T.AD_META_ASK)
    if not cab:
        out.append(T.AD_CAB_NONE.format(id=AD_ACCOUNT))
    return out, acc["id"] if cab else "", cab


async def test():
    """Звіт /reklama_test. Кожна частина окремо: одна відмова не ховає решту."""
    out = [T.AD_TEST_HEAD]
    try:
        lines, conn, cab = await _connection()
    except AdError as e:
        return "\n".join(out + [T.AD_KEY_BAD.format(why=e), "", T.AD_TEST_STOP])
    out += lines
    if not cab:
        return "\n".join(out + ["", T.AD_TEST_STOP])
    path, by = f"/ad-accounts/{cab['id']}", {"connectionId": conn}
    health, checks, money, money_error = None, {}, None, None
    try:
        health = await call("POST", path + "/health-checks", params=by)
        checks = {c.get("id"): c for c in health.get("checks") or []}
    except AdError as e:
        out.append(T.AD_HEALTH_BAD.format(why=e))
    try:
        money = await call("POST", path + "/finance-refreshes", params=by)
    except AdError as e:
        money_error = e

    out += ["", T.AD_CAB.format(name=esc(cab.get("name") or "?"), id=AD_ACCOUNT)]
    out.append(_fact(checks.get("account_status") or {"id": "account_status", "status": "unknown"}))
    cur = cab.get("currency") or (money or {}).get("currency")
    out.append(T.AD_CUR_OK.format(cur=CURRENCY) if cur == CURRENCY else T.AD_CUR_BAD.format(cur=esc(cur), need=CURRENCY) if cur else T.AD_CUR_NONE)
    out.append(_card(checks.get("payment") or {}, money, money_error))
    if (checks.get("spend_cap") or {}).get("status") in ("warning", "error"):
        out.append(_fact(checks["spend_cap"]))

    try:
        who = await call("GET", path + "/instagram-identities", params=by)
        res, pages, igs = who.get("resolved") or {}, who.get("pages") or [], who.get("accounts") or []
        page = next((p for p in pages if p.get("pageId") == res.get("pageId")), None) if res.get("pageId") else None
        ig = next((a for a in igs if str(a.get("username") or "").lower() == T.IG_NAME and not a.get("isPageBacked")), None)
        out.append(T.AD_PAGE_OK.format(name=esc(page["name"])) if page else T.AD_PAGE_SOME.format(names=esc(", ".join(str(p.get("name")) for p in pages[:5]))) if pages else T.AD_PAGE_NONE)
        out.append(T.AD_IG_NONE.format(name=T.IG_NAME) if not ig else T.AD_IG_OK.format(name=T.IG_NAME) if ig["igUserId"] == res.get("igUserId")
                   else T.AD_IG_OTHER.format(name=T.IG_NAME))
    except AdError as e:
        out.append(T.AD_WHO_BAD.format(why=e))
    out += [_fact(checks[i]) for i in ("page", "instagram", "last_refusal") if (checks.get(i) or {}).get("status") in ("warning", "error", "missing")]

    out.append("")
    if health is None:
        out.append(T.AD_READY_UNKNOWN)
    elif health.get("ready"):
        out.append(T.AD_READY)
    else:
        shown = {"account_status", "payment", "spend_cap", "page", "instagram", "last_refusal"}
        out += [_fact(b) for b in health.get("blockers") or [] if b.get("check") not in shown or (checks.get(b["check"]) or {}).get("status") == "ok"]
        out.append(T.AD_NOT_READY)
    if people_check:
        out += ["", await people_check()]
    return "\n".join(out + ["", T.AD_TEST_END])


async def test_cmd(update, context):
    await _run(update, context, "test", T.AD_TEST_WAIT, test)


async def _run(update, context, name, wait, work):
    """Довга перевірка окремо, щоб покупчині не чекали. Друге натискання, поки триває перше, нічого не запускає."""
    uid, bot = update.effective_user.id, context.bot
    if time.time() - _busy.get((uid, name), 0) < 300:
        return await posts.say(bot, uid, T.AD_TEST_BUSY)
    _busy[(uid, name)] = time.time()

    async def go():
        markup = None
        try:
            await posts.say(bot, uid, wait)
            text = await work()
            text, markup = text if isinstance(text, tuple) else (text, None)
        except AdError as e:
            text = T.AD_FAIL.format(why=e)
        except Exception as e:
            log.exception("reklama %s", name)
            text = T.AD_FAIL.format(why=esc(instagram._safe(e)[:150]) or T.IG_WHY_UNKNOWN)
        finally:
            _busy.pop((uid, name), None)
        await posts.say(bot, uid, text, markup)
    context.application.create_task(go())


# ================== /reklama_idei ==================

LAST, TOP = 25, 3           # з останніх 25 дописів (сторіс не рахуємо) вибираємо 3
PAGES = 6                   # сторіс багато: читаємо щонайбільше стільки сторінок по 100
FEW = 50                    # менше переглядів: про відгук людей судити рано
SMOOTH = 100                # щоб допис із 10 переглядами не вигравав через дві вподобайки
WEIGHT = {"shares": 3, "saves": 3, "comments": 2, "likes": 1}  # поширення й збереження найкраще показують інтерес
PRICE = re.compile(r"💰|(?<!\w)цін[аиу](?!\w)|\d{3,4}\s*(?:грн|₴|uah)", re.I)
BRAND = re.compile(r"набира\w+\s+(?:номер|цифр)|dior|діор|disney|дісней|мінні|juicy|gucci|chanel|louis|французьк\w+\s+(?:принт|шик)", re.I)
HOLIDAY = re.compile(r"нов(?:им|ого|ий)\s+рок|новорічн|миколай|різдв|велик(?:день|одн)|8\s+березня", re.I)


async def ig_account():
    """Наш Instagram у Zernio: id підключення."""
    d = await call("GET", "/accounts", params={"platform": "instagram", "limit": 100})
    got = next((a for a in d.get("data") or [] if str(a.get("username") or "").lstrip("@").lower() == T.IG_NAME), None)
    if not got:
        raise AdError(T.AD_WHY_NO_IG.format(name=T.IG_NAME))
    return got["id"]


async def last_posts():
    """Останні дописи й рілси без сторіс, від новіших."""
    ask = {"accountId": await ig_account(), "sort": "published-desc", "include": "post", "metrics": "views,reach,likes,comments,shares,saves", "limit": 100}
    out, seen = [], set()
    for _ in range(PAGES):
        d = await call("GET", "/metrics/posts", params=ask)
        for p in d.get("data") or []:
            pid, post = p.get("platformPostId"), p.get("post") or {}
            if pid and pid not in seen and post.get("mediaProductType") in ("FEED", "REELS") and p.get("platformPostUrl") and not p.get("isAd"):
                seen.add(pid)
                out.append(p)
        ask["cursor"] = (d.get("pagination") or {}).get("nextCursor")
        if len(out) >= LAST or not ask["cursor"]:
            break
    return out[:LAST]


def _num(p, name):
    v = (p.get("metrics") or {}).get(name)
    return v if isinstance(v, (int, float)) else 0


def score(p):
    """Частка людей, які відгукнулись: поширення й збереження важать найбільше."""
    return sum(_num(p, k) * w for k, w in WEIGHT.items()) / (max(_num(p, "reach"), _num(p, "views")) + SMOOTH)


def withheld(p):
    """Instagram не віддає відео допису: найчастіше через музику з його бібліотеки."""
    return any(m.get("mediaStatus") == "unavailable" for m in (p.get("post") or {}).get("mediaItems") or [])


def risk(p):
    """Музика або візерунок, схожий на бренд: у трійку такий допис не беремо."""
    return withheld(p) or bool(BRAND.search(str((p.get("post") or {}).get("content") or "")))


def _idea(p, mark):
    post = p.get("post") or {}
    text = " ".join(str(post.get("content") or "").split())
    kind = T.AD_KINDS["reel" if post.get("mediaProductType") == "REELS" else "carousel" if post.get("mediaType") == "carousel" else "video" if post.get("mediaType") == "video" else "photo"]
    day = str(p.get("publishedAt") or "")[:10].split("-")
    out = [T.AD_IDEA.format(mark=mark, kind=kind, day=f"{day[2]}.{day[1]}" if len(day) == 3 else "?", text=esc(text[:90] + ("…" if len(text) > 90 else "")) or T.AD_NO_TEXT),
           T.AD_IDEA_NUM.format(**{k: _num(p, k) for k in ("views", "likes", "comments", "saves", "shares")})]
    out += [T.AD_NOTE_FEW] if _num(p, "views") < FEW else []
    out += [T.AD_NOTE_MUSIC] if withheld(p) else []
    out += [note for rx, note in ((PRICE, T.AD_NOTE_PRICE), (BRAND, T.AD_NOTE_BRAND), (HOLIDAY, T.AD_NOTE_HOLIDAY)) if rx.search(text)]
    return "\n".join(out + [esc(p["platformPostUrl"])])


async def ideas():
    got = await last_posts()
    good = [p for p in got if score(p) > 0]
    if not good:
        return T.AD_IDEAS_NONE
    good.sort(key=score, reverse=True)  # однакові: новіший вище
    clean = [p for p in good if not risk(p)][:TOP]
    out = [T.AD_IDEAS_HEAD.format(n=len(got))]
    out += [_idea(p, f"{i}.") for i, p in enumerate(clean, 1)] or [T.AD_IDEAS_ALL_RISK]
    risky = [p for p in good if risk(p) and (len(clean) < TOP or score(p) > score(clean[-1]))][:1]
    if risky:
        out.append(T.AD_IDEAS_RISKY + "\n" + _idea(risky[0], "⚠️"))
    if clean and max(_num(p, "reach") for p in clean) < 500:
        out.append(T.AD_IDEAS_SMALL)
    keys = [[(T.BTN_AD_RUN.format(n=i), f"rk:post:{p['platformPostId']}")] for i, p in enumerate(clean, 1)]
    return "\n\n".join(out + [T.AD_IDEAS_MUSIC, T.AD_IDEAS_END]), posts.kb(keys) if keys else None


async def ideas_cmd(update, context):
    await _run(update, context, "ideas", T.AD_IDEAS_WAIT, ideas)
