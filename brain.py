"""Розум агента (Claude): відповіді людям і завдання власниці. Ключ лише в Railway → Variables: ANTHROPIC_API_KEY.
Агент знає тільки те, що є в texts.py (knowledge). Відповідь із чужими цифрами чи посиланнями людині не йде.
Тут лише думання: надсилання повідомлень у bot.py, тексти й правила для Claude у texts.py."""
import asyncio
import json
import logging
import re
from datetime import datetime

import httpx

import config
import db
import posts
import promo
import texts as T

log = logging.getLogger("agent.brain")
API = "https://api.anthropic.com/v1"
MAX_TEXT = 3000  # довші повідомлення одразу йдуть власниці
# Телефон або номер картки: такі повідомлення у Claude не надсилаємо
PRIVATE = re.compile(r"(?<!\d)(?:\+?38[\s\-(]*)?0\d{2}[\s\-)]*\d{3}[\s\-]*\d{2}[\s\-]*\d{2}(?!\d)|\+\d[\d\s\-()]{8,}\d|(?<!\d)(?:\d[ \-]?){13,}")
# Явне завдання власниці: працює, навіть коли відкрито пост або почато відповідь покупчині
TASK = re.compile(r"\s*(?:будь ласка[, ]+)?(?:(?:напиши|придумай|склади|підготуй)\s+(?:мені\s+)?(?:[\w'’]+\s+){0,3}?"
                  r"(?:пост|тем|іде|відповід|текст|опис|сторіс|сценарі|заголов|привітан)|"
                  r"відповідь\s+(?:клієнт|покупчин|покупц|людин))", re.I)
LINK = re.compile(r"(?:https?://|www\.|t\.me/)\S+|@\w+|\b[\w-]+\.(?:com|ua|net|org|shop|store)\b\S*", re.I)


class BrainError(Exception):
    """Текст уже зрозумілий власниці. kind: щоб не писати їй те саме кілька разів на день."""

    def __init__(self, kind):
        super().__init__(T.BRAIN_WHY[kind])
        self.kind = kind


def _headers():
    return {"x-api-key": config.ANTHROPIC_API_KEY, "anthropic-version": "2026-10-21"}


async def _post(body, timeout):
    async with httpx.AsyncClient(timeout=timeout) as c:
        r = await c.post(f"{API}/messages", headers=_headers(), json=body)
    return r.status_code, r.text


async def _get(path):
    async with httpx.AsyncClient(timeout=10) as c:
        r = await c.get(f"{API}/{path}", headers=_headers())
    return r.status_code, r.text


def _why(code, raw):
    low = raw.lower()
    if code in (401, 403):
        return "bad_key"
    if code == 402 or "credit balance" in low or "usage limit" in low or "spend_limit" in low:
        return "money"
    return "limit" if code == 429 else "down"


async def _ask(model, system, data, schema, max_tokens, effort, timeout):
    """Повертає словник за схемою або кидає BrainError. Тимчасовий збій: ще одна спроба."""
    if not config.ANTHROPIC_API_KEY:
        raise BrainError("no_key")
    body = {"model": model, "max_tokens": max_tokens, "system": system,
            "messages": [{"role": "user", "content": json.dumps(data, ensure_ascii=False, indent=1)}],
            "output_config": {"effort": effort, "format": {"type": "json_schema", "schema": schema}}}
    kind = "down"
    for attempt in range(2):
        if attempt:
            await asyncio.sleep(1.5)
        try:
            code, raw = await _post(body, timeout)
        except httpx.HTTPError as e:
            log.warning("claude: %s", type(e).__name__)
            continue
        if code != 200:
            kind = _why(code, raw)
            log.warning("claude: %s %s", code, raw[:300])
            if kind in ("bad_key", "money") or 400 <= code < 429:
                break
            continue
        try:
            d = json.loads(raw)
            if d.get("stop_reason") != "end_turn":
                raise ValueError(d.get("stop_reason"))
            return json.loads("".join(b["text"] for b in d["content"] if b.get("type") == "text"))
        except (ValueError, KeyError, TypeError, AttributeError) as e:
            log.warning("claude: погана відповідь: %r", e)
    raise BrainError(kind)


async def check():
    """Чи підходить ключ. Нічого не коштує: лише питає, чи є така модель. Повертає рядок для власниці."""
    kind = "no_key"
    if config.ANTHROPIC_API_KEY:
        try:
            code, raw = await _get(f"models/{config.CLAUDE_PEOPLE}")
            if code == 200:
                return T.BRAIN_OK
            log.warning("claude check: %s %s", code, raw[:300])
            kind = _why(code, raw)
        except httpx.HTTPError as e:
            log.warning("claude check: %s", type(e).__name__)
            kind = "down"
    return T.BRAIN_BAD.format(why=T.BRAIN_WHY[kind])


# ================== що агент знає ==================

def _flat(text):
    return posts.plain(re.sub(r'<a href="([^"]+)">(.*?)</a>', r"\2 (\1)", text))


def knowledge():
    models = "\n\n".join(f"[{key}] {name}\n{_flat(text)}" for key, (name, text) in T.PRODUCTS.items())
    sold = [name for name in T.SOLD.values()] + [f"{T.PRODUCTS[k][0]}: розмір {x}" for k, x in T.SOLD_SIZES.items() if k in T.PRODUCTS]
    return T.BRAIN_KNOWS.format(sold="\n".join(sold) or "нічого", about=_flat(promo.about()), models=models, contacts=_flat(T.CONTACTS),
                                gift=T.BRAIN_GIFT if T.GIFT_FILE else T.BRAIN_NO_GIFT)


def reel():
    """Цифри з рілсу. Окремо від knowledge: ці числа не мають послаблювати перевірку вигаданих чисел (odd)."""
    rows = [f"{n} = [{k}] {T.PRODUCTS[k][0]}" if k in T.PRODUCTS else f"{n} = {T.SOLD.get(k, k)}: {T.REEL_GONE}" for n, k in T.REEL.items()]
    return "\n\n" + T.BRAIN_REEL.format(rows="\n".join(rows), gone=T.REEL_GONE) if rows else ""


def odd(reply, source):
    """Цифри й посилання, яких немає ні в агенті, ні в розмові. Половину й подвоєне дозволяємо: обхват і півобхват, дві піжами."""
    known = posts.numbers(source)
    for n in list(known):
        if n.isdigit():
            known |= {str(int(n) * 2)} | ({str(int(n) // 2)} if int(n) % 2 == 0 else {f"{int(n) // 2},5", f"{int(n) // 2}.5"})
    links = [x.rstrip(".,;:!?)»") for x in LINK.findall(reply)]
    return sorted(posts.numbers(posts.esc(reply)) - known) + [x for x in links if x.lower() not in source.lower()]


# ================== відповідь людині ==================

def _obj(**props):
    return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}


PROMISE = re.compile(r"(?<!\w)переда(?:м|ю|ла|мо)(?!\w)", re.I)
PROMISE_START = re.compile(r"\s*(?:(?:я|вже|зараз|тому|тож|тоді)\s+)*переда(?:м|ю|ла|мо)(?!\w)", re.I)


async def _people(rules, data, before, extra):
    """Спільне для особистих і групи. Повертає (відповідь або "" якщо їй не можна вірити, [ключі моделей], чи кликати власницю, усі поля)."""
    know = knowledge()
    data = {"розмова раніше": [{"хто": T.BRAIN_WHO[r], "текст": PRIVATE.sub("(номер приховано)", t)} for r, t in before], **data}
    d = await _ask(config.CLAUDE_PEOPLE, promo.rules(rules) + "\n\n" + know + reel(), data,
                   _obj(reply={"type": "string"}, models={"type": "array", "items": {"type": "string", "enum": list(T.PRODUCTS)}},
                        to_owner={"type": "boolean"}, **{k: {"type": "boolean"} for k in extra}), 3000, "low", 25)
    answer = posts.no_dash(str(d.get("reply") or "")).strip()[:3500]
    keys = list(dict.fromkeys(k for k in d.get("models") or [] if k in T.PRODUCTS))[:3]
    wrong = odd(answer, " ".join([posts.esc(know)] + [posts.esc(v) for v in data.values() if isinstance(v, str)] + [posts.esc(t) for _, t in before]))
    if wrong or not answer:
        log.warning("claude: зайве у відповіді: %s", wrong)
        return "", keys, True, d
    # Пообіцяла передати: отже, справді передаємо
    return answer, keys, bool(d.get("to_owner")) or bool(PROMISE.search(answer)), d


async def reply(text, before):
    """before: [(хто, текст), ...]"""
    return (await _people(T.BRAIN_PEOPLE, {"нове повідомлення": text}, before, ()))[:3]


async def reply_group(text, before, post="", quoted=""):
    """Те саме для групи. post: пост магазину, під яким питають; quoted: повідомлення агента, на яке відповідають."""
    data = {"пост магазину, під яким пишуть": post, "повідомлення, на яке відповідає людина": quoted, "нове повідомлення": text}
    return await _people(T.BRAIN_PEOPLE + "\n\n" + T.BRAIN_GROUP, {k: v for k, v in data.items() if v}, before, ("answer", "order"))


HELLO = re.compile(r"\s*(?:добрий (?:день|вечір|ранок)|доброго (?:дня|ранку|вечора)|вітаю|привіт|здрастуйте|добридень)(?!\w)[^\w]*", re.I)


# Слова, яких у живій відповіді бути не має: обіцянку «уточню» програма додає сама, про себе говорить лише LIVE_BOT
WAIT = re.compile(r"(?<!\w)(?:переда(?:м|ю|ла|мо)|уточн(?:ю|имо)|перевір(?:ю|имо)|запитаю|спитаю|хвилинк\w+)(?!\w)", re.I)
SELF = re.compile(r"(?<!\w)(?:ШІ|AI|бот(?:а|ом|у|и)?|помічни\w+|штучн\w+|нейромереж\w*|автоматичн\w+)(?!\w)|(?<!\w)я\s+(?:(?:це|не|справді|звичайна|жива)\s+)*(?:Ольга|Оля|людина|жива)(?!\w)", re.I)


async def reply_live(text, before, rules):
    """Direct і особисті власниці: коротко, як пише вона сама. Повертає (відповідь або "", [моделі], чи кликати власницю, поля)."""
    answer, keys, call, d = await _people("\n\n".join((T.BRAIN_PEOPLE, T.BRAIN_LIVE, rules)), {"нове повідомлення": text}, before,
                                          ("answer", "order", "photo", "bot", "like") + (("form", "sizes", "pause") if rules.startswith(T.BRAIN_DIRECT) else ()))
    if liked(d):  # розмову завершено: слів не треба
        return "", [], False, d
    call = bool(call or d.get("order") or d.get("pause") or WAIT.search(answer))
    if d.get("bot") and not answer and not d.get("to_owner"):
        call = False
    answer = _clean(answer)
    if d.get("bot"):  # прямо спитали, чи це бот: завжди правда, тими самими словами
        answer = (T.LIVE_BOT + " " + answer).strip()
    return answer[:1].upper() + answer[1:], keys, call, d


def _clean(answer):
    """Без привітання, обіцянок і слів про себе: це додає програма."""
    answer = HELLO.sub("", answer, count=1) if HELLO.match(answer) else answer
    return re.sub(r"[^.!?\n]+[.!?❤✨🫶]*", lambda m: "" if WAIT.search(m[0]) or SELF.search(m[0]) else m[0], answer).strip()


async def reply_comment(text, before, post):
    """Коментар під постом в Instagram, бачать усі. Повертає (відповідь або "", [моделі], чи кликати власницю, поля)."""
    answer, keys, _, d = await _people(T.BRAIN_PEOPLE + "\n\n" + T.BRAIN_COMMENT, {"пост магазину, під яким пишуть": post, "новий коментар": text}, before,
                                       ("answer", "order", "sized", "photo", "thanks", "bot"))
    answer = _clean(answer)
    if d.get("bot"):
        return T.LIVE_BOT, keys, False, {**d, "answer": True, "order": False, "photo": False, "thanks": False}
    return answer[:1].upper() + answer[1:], keys, bool(d.get("to_owner")), d


def liked(d):
    """Досить сердечка: «навзаєм», «ок», смайлик."""
    return bool(d.get("like")) and not any(d.get(k) for k in ("to_owner", "order", "photo", "bot", "pause"))


def quiet(d):
    """Не про магазин: мовчимо."""
    return not (d.get("answer") or d.get("to_owner") or d.get("order") or d.get("bot") or d.get("pause"))


def hold(answer, d=None):
    """Відповідь, коли далі пише власниця."""
    return (answer + "\n\n" if answer else "") + (T.LIVE_ORDER if d and d.get("order") else T.LIVE_WAIT)


def hello(text):
    return (T.LIVE_HELLO if 5 <= datetime.now(config.TZ).hour < 18 else T.LIVE_HELLO_EVENING) + " " + text


def with_passed(answer, full, short):
    """Додає «передала Ользі» рівно один раз, навіть якщо Claude уже сказав про це сам."""
    rest = " ".join(x for x in re.split(r"(?<=[.!?❤✨🫶])[ \t]+", answer) if not PROMISE_START.match(x)).strip()
    if not rest:
        return full
    return rest + "\n\n" + (short if PROMISE.search(rest) else full)


async def warn(bot, e):
    """Причину збою власниця отримує раз на день."""
    day = datetime.now(config.TZ).strftime("%Y-%m-%d")
    if db.kv(f"ai_warn:{e.kind}") != day:
        db.kv(f"ai_warn:{e.kind}", day)
        await posts.tell_owners(bot, T.BRAIN_WARN.format(why=e))


def left_today(uid):
    """Чи лишився в людини денний ліміт (особисті й група разом)."""
    day = datetime.now(config.TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    return db.ai_count(uid, int(day.timestamp())) < T.AI_LIMIT_DAY


# ================== завдання власниці ==================

async def task(text, before):
    """Повертає {"kind": "post" або "other", "text": HTML, "note": зауваження власниці}"""
    know = knowledge()
    talk = [{"хто": T.BRAIN_WHO[r], "текст": t} for r, t in before]
    d = await _ask(config.CLAUDE_OWNER, T.BRAIN_OWNER + "\n\n" + know, {"розмова раніше": talk, "завдання": text},
                   _obj(kind={"type": "string", "enum": ["post", "other"]}, text={"type": "string"}, note={"type": "string"}),
                   8000, "medium", 90)
    out = posts.clean(str(d.get("text") or ""))
    if not out:
        raise BrainError("down")
    source = " ".join([posts.esc(know), posts.esc(text)] + [posts.esc(t) for r, t in before if r == "task"])
    nums = [n for n in odd(posts.plain(out), source) if not (n.isdigit() and len(n) == 1)]  # 1. 2. 3. це нумерація
    note = posts.esc(posts.no_dash(str(d.get("note") or "")).strip())
    if nums:
        note += ("\n\n" if note else "") + T.TASK_NUMBERS.format(nums=posts.esc(", ".join(nums)))
    return {"kind": d.get("kind"), "text": out, "note": note}
