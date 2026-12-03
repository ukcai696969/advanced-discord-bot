"""Shared SQLite storage for the bot and the dashboard.

Single file, stdlib sqlite3 only. Every module imports this.
Database file: bot.db next to this file (override with DATABASE_PATH env).
"""
import json
import os
import sqlite3
import time

DB_PATH = os.environ.get("DATABASE_PATH", os.path.join(os.path.dirname(__file__), "bot.db"))


def get_conn():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = get_conn()
    cur = conn.cursor()
    cur.executescript("""
    CREATE TABLE IF NOT EXISTS guild_settings (
        guild_id INTEGER PRIMARY KEY,
        mod_log_channel_id INTEGER,
        welcome_channel_id INTEGER,
        welcome_message TEXT DEFAULT 'Welcome {user} to {server}!',
        xp_rate REAL DEFAULT 1.0,
        xp_per_message_min INTEGER DEFAULT 5,
        xp_per_message_max INTEGER DEFAULT 15,
        automod_enabled INTEGER DEFAULT 1,
        automod_spam INTEGER DEFAULT 1,
        automod_caps INTEGER DEFAULT 1,
        automod_links INTEGER DEFAULT 0,
        automod_badwords INTEGER DEFAULT 1,
        badwords TEXT DEFAULT '[]',
        levels_enabled INTEGER DEFAULT 1,
        economy_enabled INTEGER DEFAULT 1,
        games_enabled INTEGER DEFAULT 1,
        tickets_enabled INTEGER DEFAULT 1,
        ticket_category_id INTEGER,
        suggestions_channel_id INTEGER
    );
    CREATE TABLE IF NOT EXISTS users (
        guild_id INTEGER, user_id INTEGER,
        xp INTEGER DEFAULT 0, level INTEGER DEFAULT 0,
        coins INTEGER DEFAULT 0, last_daily INTEGER DEFAULT 0,
        daily_streak INTEGER DEFAULT 0, last_work INTEGER DEFAULT 0,
        PRIMARY KEY (guild_id, user_id)
    );
    CREATE TABLE IF NOT EXISTS warns (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        guild_id INTEGER, user_id INTEGER, moderator_id INTEGER,
        reason TEXT, created_at INTEGER
    );
    CREATE TABLE IF NOT EXISTS level_roles (
        guild_id INTEGER, level INTEGER, role_id INTEGER,
        PRIMARY KEY (guild_id, level)
    );
    CREATE TABLE IF NOT EXISTS shop_items (
        guild_id INTEGER, name TEXT, price INTEGER, role_id INTEGER,
        description TEXT DEFAULT '', PRIMARY KEY (guild_id, name)
    );
    CREATE TABLE IF NOT EXISTS tickets (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        guild_id INTEGER, user_id INTEGER, channel_id INTEGER,
        topic TEXT, status TEXT DEFAULT 'open', created_at INTEGER
    );
    CREATE TABLE IF NOT EXISTS reminders (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER, guild_id INTEGER, channel_id INTEGER,
        text TEXT, remind_at INTEGER, created_at INTEGER
    );
    CREATE TABLE IF NOT EXISTS suggestions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        guild_id INTEGER, user_id INTEGER, message_id INTEGER,
        text TEXT, upvotes INTEGER DEFAULT 0, downvotes INTEGER DEFAULT 0,
        created_at INTEGER
    );
    CREATE TABLE IF NOT EXISTS polls (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        guild_id INTEGER, message_id INTEGER, question TEXT,
        options TEXT, votes TEXT DEFAULT '{}', created_at INTEGER
    );
    """)
    conn.commit()
    conn.close()


def get_guild_settings(guild_id):
    conn = get_conn()
    row = conn.execute("SELECT * FROM guild_settings WHERE guild_id=?", (guild_id,)).fetchone()
    if row is None:
        conn.execute("INSERT OR IGNORE INTO guild_settings (guild_id) VALUES (?)", (guild_id,))
        conn.commit()
        row = conn.execute("SELECT * FROM guild_settings WHERE guild_id=?", (guild_id,)).fetchone()
    conn.close()
    return dict(row)


def update_guild_settings(guild_id, **fields):
    if not fields:
        return
    get_guild_settings(guild_id)
    conn = get_conn()
    cols = ", ".join(f"{k}=?" for k in fields)
    conn.execute(f"UPDATE guild_settings SET {cols} WHERE guild_id=?", (*fields.values(), guild_id))
    conn.commit()
    conn.close()


def get_user(guild_id, user_id):
    conn = get_conn()
    row = conn.execute("SELECT * FROM users WHERE guild_id=? AND user_id=?", (guild_id, user_id)).fetchone()
    if row is None:
        conn.execute("INSERT OR IGNORE INTO users (guild_id, user_id) VALUES (?, ?)", (guild_id, user_id))
        conn.commit()
        row = conn.execute("SELECT * FROM users WHERE guild_id=? AND user_id=?", (guild_id, user_id)).fetchone()
    conn.close()
    return dict(row)


def update_user(guild_id, user_id, **fields):
    if not fields:
        return
    get_user(guild_id, user_id)
    conn = get_conn()
    cols = ", ".join(f"{k}=?" for k in fields)
    conn.execute(f"UPDATE users SET {cols} WHERE guild_id=? AND user_id=?", (*fields.values(), guild_id, user_id))
    conn.commit()
    conn.close()


def add_warn(guild_id, user_id, moderator_id, reason):
    conn = get_conn()
    cur = conn.execute(
        "INSERT INTO warns (guild_id, user_id, moderator_id, reason, created_at) VALUES (?, ?, ?, ?, ?)",
        (guild_id, user_id, moderator_id, reason, int(time.time())))
    conn.commit()
    wid = cur.lastrowid
    conn.close()
    return wid


def get_warns(guild_id, user_id):
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM warns WHERE guild_id=? AND user_id=? ORDER BY created_at DESC",
        (guild_id, user_id)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def now():
    return int(time.time())


def _json_loads(s, default):
    try:
        return json.loads(s) if s else default
    except Exception:
        return default


def json_loads(s, default=None):
    return _json_loads(s, default if default is not None else [])
