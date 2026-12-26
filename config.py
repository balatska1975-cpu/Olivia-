"""Налаштування. Значення ключів беруться ТІЛЬКИ з Railway → Variables, у коді їх немає."""
import os
from zoneinfo import ZoneInfo

BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
# Telegram ID власниці (можна кілька через кому). Дізнатися свій ID: напишіть агенту /myid.
ADMIN_IDS = [int(x) for x in os.environ.get("ADMIN_ID", "").replace(" ", "").split(",") if x.strip().isdigit()]
DB_PATH = os.environ.get("DB_PATH", "bot.db")  # на Railway: /data/bot.db (диск Volume у /data)
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()  # ШІ для постів: голосові й оформлення тексту
# Моделі по черзі: якщо перша зайнята чи недоступна, агент пробує наступну
GEMINI_MODELS = [m.strip() for m in os.environ.get(
    "GEMINI_MODEL", "gemini-3.8-flash,gemini-3.6-flash,gemini-3.5-flash-lite").split(",") if m.strip()]
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "").strip()  # Claude: відповіді людям і завдання власниці
CLAUDE_PEOPLE = "claude-haiku-5-5"   # відповідає людям: найдешевша модель
CLAUDE_OWNER = "claude-sonnet-5-6"   # пише тексти власниці
ZERNIO_API_KEY = os.environ.get("ZERNIO_API_KEY", "").strip()  # Instagram через Zernio
# Адреса агента в інтернеті: звідти Instagram забирає фото й відео. Railway сам дає RAILWAY_PUBLIC_DOMAIN, коли є домен.
_url = (os.environ.get("PUBLIC_URL", "").strip() or os.environ.get("RAILWAY_PUBLIC_DOMAIN", "").strip()).rstrip("/")
PUBLIC_URL = "https://" + _url.split("://")[-1] if _url else ""
PORT = int(os.environ.get("PORT") or 8080) if (os.environ.get("PORT") or "8080").isdigit() else 8080
TZ = ZoneInfo(os.environ.get("TZ_NAME", "Europe/Kyiv"))


MAIN_ID = ADMIN_IDS[0] if ADMIN_IDS else 0  # головна власниця: тільки їй ідуть копії бази


def is_admin(uid):
    return uid in ADMIN_IDS


def is_main(uid):
    return bool(MAIN_ID) and uid == MAIN_ID
