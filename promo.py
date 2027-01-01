"""Акція «Безкоштовна доставка»: вмикається і вимикається сама за часом (T.PROMO_FROM, T.PROMO_TO, за Києвом).
Час звіряється під час кожної відповіді, тому перезапуск не потрібен. Тексти: PROMO_... у texts.py."""
from datetime import datetime, timedelta

import config
import texts as T


def _at(text):
    return datetime.strptime(text, "%d.%m.%Y %H:%M").replace(tzinfo=config.TZ)


def now():
    return datetime.now(config.TZ)


def on():
    return _at(T.PROMO_FROM) <= now() < _at(T.PROMO_TO)


def ended():
    """Два тижні після акції: у старих розмовах ще видно слова про безкоштовну доставку."""
    return _at(T.PROMO_TO) <= now() < _at(T.PROMO_TO) + timedelta(days=14)


def about():
    return T.ABOUT.replace(T.DELIVERY_PRICE, T.PROMO_DELIVERY) if on() else T.ABOUT


def line(text):
    """Рядок про акцію в кінці тексту: вітання, фото й опис моделі."""
    return f"{text}\n\n{T.PROMO_LINE}" if on() else text


def rules(text):
    """Правила для Claude: на час акції без слів, що доставку оплачує покупчиня."""
    if on():
        for old, new in T.PROMO_SWAP:
            text = text.replace(old, new)
        return text + "\n\n" + T.PROMO_RULES
    return text + "\n\n" + T.PROMO_ENDED if ended() else text
