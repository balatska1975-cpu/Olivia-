"""ШІ (Google Gemini): розшифровує голосові й розбирає команди власниці щодо постів. Ключ лише в Railway: GEMINI_API_KEY."""
import asyncio
import base64
import json
import logging
import time

import httpx

import config
import texts as T

log = logging.getLogger("agent.ai")
URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"


class AIError(Exception):
    """Текст помилки вже зрозумілий власниці."""


async def _post(url, headers, body):
    async with httpx.AsyncClient(timeout=60) as c:
        r = await c.post(url, headers=headers, json=body)
    return r.status_code, r.text


async def _ask(parts, check, limit=90):
    """Питає моделі по черзі, усі разом не довше за limit секунд. check(текст) повертає результат або кидає ValueError, якщо відповідь негодяща."""
    if not config.GEMINI_API_KEY:
        raise AIError(T.AI_NO_KEY)
    why, end = T.AI_DOWN, time.monotonic() + limit
    for i, model in enumerate(config.GEMINI_MODELS, 1):
        left = end - time.monotonic()
        if left < 2:
            break
        if i < len(config.GEMINI_MODELS):  # перша модель не забирає весь час: лишаємо і наступній
            left = min(left, limit * 0.6)
        try:
            code, raw = await asyncio.wait_for(_post(URL.format(model=model), {"x-goog-api-key": config.GEMINI_API_KEY},
                                    {"contents": [{"role": "user", "parts": parts}]}), left)
        except (httpx.HTTPError, asyncio.TimeoutError) as e:
            log.warning("gemini %s: %s", model, type(e).__name__)
            continue
        if code != 200:
            log.warning("gemini %s: %s %s", model, code, raw[:300])
            if code in (401, 403) or "API_KEY_INVALID" in raw:
                raise AIError(T.AI_BAD_KEY)
            if code == 429:
                why = T.AI_LIMIT
            continue
        try:
            got = json.loads(raw)["candidates"][0]["content"].get("parts") or []
            return check("".join(p.get("text", "") for p in got if not p.get("thought")).strip())
        except (ValueError, KeyError, IndexError, TypeError, AttributeError) as e:
            log.warning("gemini %s: погана відповідь: %r", model, e)
    raise AIError(why)


async def transcribe(data, mime):
    return await _ask([{"text": T.AI_VOICE},
                       {"inlineData": {"mimeType": mime, "data": base64.b64encode(bytes(data)).decode()}}], str)


def _json(text):
    a, b = text.find("{"), text.rfind("}")
    if a < 0 or b < a:
        raise ValueError("немає JSON")
    d = json.loads(text[a:b + 1], strict=False)
    if d.get("action") not in ("new", "edit", "none"):
        raise ValueError("немає action")
    return d


async def parse(message_html, groups, now_text, draft=None):
    data = {"зараз": now_text, "підключені групи": groups, "поточний пост": draft, "повідомлення власниці": message_html}
    return await _ask([{"text": T.AI_POST + "\n\n" + json.dumps(data, ensure_ascii=False, indent=1)}], _json, limit=30)
