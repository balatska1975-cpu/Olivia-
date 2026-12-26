"""База агента (SQLite). Таблиці: users (люди), kv (прапорці й налаштування), events (що люди робили).
Додаткові модулі (наприклад, launch.py) створюють свої таблиці самі у своєму setup()."""
import sqlite3
import time
from contextlib import contextmanager

import config


@contextmanager
def conn(path=None):
    c = sqlite3.connect(path or config.DB_PATH)
    c.row_factory = sqlite3.Row
    try:
        yield c
        c.commit()
    finally:
        c.close()


def init(path=None):
    with conn(path) as c:
        c.execute("""CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY, name TEXT, username TEXT, src TEXT,
            joined INTEGER, last_seen INTEGER, blocked INTEGER DEFAULT 0)""")
        c.execute("CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT)")
        c.execute("CREATE TABLE IF NOT EXISTS events (user_id INTEGER, ev TEXT, extra TEXT, at INTEGER)")
        # Розмови з агентом: role = user / agent / owner (люди), task / result (завдання власниці); ai = чи відповідав Claude
        c.execute("""CREATE TABLE IF NOT EXISTS dialog (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, role TEXT,
            text TEXT, ai INTEGER DEFAULT 0, passed INTEGER DEFAULT 0, at INTEGER)""")
        c.execute("CREATE INDEX IF NOT EXISTS dialog_user ON dialog (user_id, at)")
        # Раніше «напряму» записувалось як direct і змішувалось з міткою ?start=direct. Один раз переносимо старі записи.
        if not c.execute("SELECT 1 FROM kv WHERE key='src_split'").fetchone():
            c.execute("UPDATE users SET src='' WHERE src='direct'")
            c.execute("INSERT INTO kv (key, value) VALUES ('src_split', '1')")


def touch_user(uid, name, username, src=""):
    """Записує людину. Повертає True, якщо вона нова."""
    now = int(time.time())
    with conn() as c:
        row = c.execute("SELECT user_id FROM users WHERE user_id=?", (uid,)).fetchone()
        if row:
            c.execute("UPDATE users SET name=?, username=?, last_seen=?, blocked=0 WHERE user_id=?",
                      (name, username, now, uid))
            return False
        c.execute("INSERT INTO users (user_id, name, username, src, joined, last_seen) VALUES (?,?,?,?,?,?)",
                  (uid, name, username, src or "", now, now))
        return True


def user(uid):
    with conn() as c:
        r = c.execute("SELECT user_id, name, username, src, joined FROM users WHERE user_id=?", (uid,)).fetchone()
    return dict(r) if r else None


def active_ids():
    with conn() as c:
        return [r[0] for r in c.execute("SELECT user_id FROM users WHERE COALESCE(blocked,0)=0").fetchall()]


def set_blocked(uid, value=1):
    with conn() as c:
        c.execute("UPDATE users SET blocked=? WHERE user_id=?", (value, uid))


def stats():
    s = full_stats()
    return s["total"], s["week"], s["src"][:10]


def full_stats():
    """Для /stats. Власниці в підрахунку немає."""
    now, ids = int(time.time()), config.ADMIN_IDS
    who = f"user_id NOT IN ({','.join('?' * len(ids))})"
    with conn() as c:
        def count(cond="1=1", *a):
            return c.execute(f"SELECT COUNT(*) FROM users WHERE {who} AND {cond}", (*ids, *a)).fetchone()[0]
        return {"total": count(), "day": count("joined>=?", now - 86400), "week": count("joined>=?", now - 7 * 86400),
                "blocked": count("COALESCE(blocked,0)=1"),
                "src": [tuple(r) for r in c.execute(
                    f"SELECT COALESCE(src,''), COUNT(*) FROM users WHERE {who} GROUP BY 1 ORDER BY 2 DESC", ids).fetchall()],
                "last": [dict(r) for r in c.execute(
                    f"SELECT name, username, src, joined FROM users WHERE {who} ORDER BY joined DESC, rowid DESC LIMIT 10", ids).fetchall()]}


def kv(key, value=None):
    """kv("ключ") читає, kv("ключ", "значення") записує."""
    with conn() as c:
        if value is None:
            r = c.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
            return r[0] if r else None
        c.execute("INSERT OR REPLACE INTO kv (key, value) VALUES (?,?)", (key, str(value)))
        return value


def log_ev(uid, ev, extra=""):
    with conn() as c:
        c.execute("INSERT INTO events (user_id, ev, extra, at) VALUES (?,?,?,?)", (uid, ev, extra, int(time.time())))


# ================== розмови з агентом ==================

KEEP_TALK = 30 * 86400  # розмови старші за 30 днів видаляються самі


def say_add(uid, role, text, ai=0, passed=0):
    now = int(time.time())
    with conn() as c:
        c.execute("DELETE FROM dialog WHERE at<?", (now - KEEP_TALK,))
        return c.execute("INSERT INTO dialog (user_id, role, text, ai, passed, at) VALUES (?,?,?,?,?,?)",
                         (uid, role, text, ai, passed, now)).lastrowid


def say_get(rid):
    with conn() as c:
        r = c.execute("SELECT * FROM dialog WHERE id=?", (rid,)).fetchone()
    return dict(r) if r else None


def say_passed(rid):
    """Позначає, що повідомлення передано власниці. True лише першого разу: подвійне натискання не передасть двічі."""
    with conn() as c:
        return c.execute("UPDATE dialog SET passed=1 WHERE id=? AND passed=0", (rid,)).rowcount == 1


def talk(uid, roles, n=8, hours=24, before=None):
    """Останні n повідомлень розмови, від старіших до новіших: [(role, text), ...]"""
    with conn() as c:
        rows = c.execute(f"""SELECT role, text FROM dialog WHERE user_id=? AND at>=? AND id<? AND role IN ({','.join('?' * len(roles))})
                             ORDER BY id DESC LIMIT ?""", (uid, int(time.time()) - hours * 3600, before or 2 ** 62, *roles, n)).fetchall()
    return [(r[0], r[1]) for r in reversed(rows)]


def ai_count(uid, since):
    with conn() as c:
        return c.execute("SELECT COUNT(*) FROM dialog WHERE user_id=? AND ai=1 AND at>=?", (uid, since)).fetchone()[0]
