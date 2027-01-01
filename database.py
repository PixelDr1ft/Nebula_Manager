"""Centralized SQLite persistence, schema initialization, migrations, and async DB helpers."""

from __future__ import annotations

import asyncio
import os
import sqlite3
import threading
import time
from typing import Any, Callable, Optional

import aiosqlite
from theme import THEME_PANEL_DEFAULT_HEX

# Anchor default persistence to the project root (the directory containing database.py,
# bot.py, and Nebula_manager.py), while respecting BOT_DB_PATH and an existing CWD test DB.
_PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
_SCRIPT_DIR = _PROJECT_ROOT
_DB_LOCK = threading.RLock()
ERROR_ALERT_DEFAULT_OWNER_ID = int(
    (os.getenv("ERROR_ALERT_OWNER_ID") or "1390380473913573426").strip() or "1390380473913573426"
)


def resolve_db_path() -> str:
    """Resolve the active SQLite database path without silently creating an orphan DB."""
    env_db_path = (os.getenv("BOT_DB_PATH") or "").strip()
    if env_db_path:
        return os.path.abspath(env_db_path)
    cwd_db_path = os.path.abspath("moderation.sqlite3")
    if os.path.isfile(cwd_db_path):
        return cwd_db_path
    return os.path.join(_PROJECT_ROOT, "moderation.sqlite3")


def open_connection(db_path: Optional[str] = None) -> sqlite3.Connection:
    """Open a SQLite connection safe for async worker thread offloading."""
    target = os.path.abspath(db_path) if db_path else resolve_db_path()
    conn = sqlite3.connect(target, check_same_thread=False, timeout=30.0)
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000")
    except sqlite3.Error:
        pass
    return conn


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, declaration: str) -> None:
    existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    if column not in existing:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")


def init_database(conn: sqlite3.Connection) -> None:
    """Initialize all 74 Nebula Manager SQLite tables, indexes, and safe schema migrations."""
    with _DB_LOCK:
        conn.execute("""CREATE TABLE IF NOT EXISTS active_polls (
          message_id INTEGER PRIMARY KEY,
          guild_id INTEGER NOT NULL,
          channel_id INTEGER NOT NULL,
          question TEXT NOT NULL,
          choices_json TEXT NOT NULL,
          end_timestamp INTEGER NOT NULL,
          author_id INTEGER NOT NULL,
          closed INTEGER NOT NULL DEFAULT 0
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS poll_votes (
          message_id INTEGER NOT NULL,
          user_id INTEGER NOT NULL,
          choice_index INTEGER NOT NULL,
          PRIMARY KEY(message_id, user_id)
        )""")
        conn.commit()

        # Public Litecoin addresses are stored per Discord user. Never store private keys.
        conn.execute("""CREATE TABLE IF NOT EXISTS litecoin_addresses (
          user_id INTEGER PRIMARY KEY,
          address TEXT NOT NULL,
          updated_at REAL NOT NULL
        )""")
        conn.commit()

        conn.execute("""
        CREATE TABLE IF NOT EXISTS command_roles (
          guild_id INTEGER NOT NULL,
          command_name TEXT NOT NULL,
          role_id INTEGER NOT NULL,
          PRIMARY KEY (guild_id, command_name, role_id)
        )
        """)
        conn.commit()

        conn.execute("""CREATE TABLE IF NOT EXISTS ultraimmune_roles (
          guild_id INTEGER NOT NULL, role_id INTEGER NOT NULL,
          PRIMARY KEY (guild_id, role_id)
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS blocked_terms (
          guild_id INTEGER NOT NULL, kind TEXT NOT NULL, phrase TEXT NOT NULL,
          PRIMARY KEY (guild_id, kind, phrase)
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS autoresets (
          guild_id INTEGER NOT NULL, channel_id INTEGER NOT NULL,
          interval_seconds INTEGER NOT NULL, next_run REAL NOT NULL,
          PRIMARY KEY (guild_id, channel_id)
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS autoresponders (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          guild_id INTEGER NOT NULL, trigger TEXT NOT NULL, reply TEXT NOT NULL,
          match_mode TEXT NOT NULL DEFAULT 'contains',
          UNIQUE(guild_id, trigger)
        )""")
        conn.commit()
        conn.execute("""CREATE TABLE IF NOT EXISTS autoreactors (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          guild_id INTEGER NOT NULL, trigger TEXT NOT NULL,
          match_mode TEXT NOT NULL, emoji TEXT NOT NULL,
          UNIQUE(guild_id, trigger, match_mode)
        )""")
        conn.commit()
        conn.execute("""CREATE TABLE IF NOT EXISTS tempbans (
          guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, unban_at REAL NOT NULL,
          PRIMARY KEY (guild_id, user_id)
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS temporary_roles (
          guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, role_id INTEGER NOT NULL,
          remove_at REAL NOT NULL,
          PRIMARY KEY (guild_id, user_id, role_id)
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS giveaways (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          guild_id INTEGER NOT NULL, channel_id INTEGER NOT NULL, message_id INTEGER,
          prize TEXT NOT NULL, winners_count INTEGER NOT NULL,
          ends_at REAL NOT NULL, ended INTEGER NOT NULL DEFAULT 0
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS giveaway_entries (
          giveaway_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
          PRIMARY KEY (giveaway_id, user_id)
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS reminders (
          id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
          channel_id INTEGER NOT NULL, remind_at REAL NOT NULL, message TEXT NOT NULL,
          confirm_message_id INTEGER
        )""")
        try:
            conn.execute("ALTER TABLE reminders ADD COLUMN confirm_message_id INTEGER")
        except sqlite3.OperationalError:
            pass

        conn.execute("""CREATE TABLE IF NOT EXISTS suggestion_settings (
          guild_id INTEGER PRIMARY KEY, channel_id INTEGER NOT NULL
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS afk_status (
          guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, reason TEXT NOT NULL, since REAL NOT NULL,
          PRIMARY KEY (guild_id, user_id)
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS sticky_messages (
          guild_id INTEGER NOT NULL, channel_id INTEGER NOT NULL,
          content TEXT NOT NULL, message_id INTEGER,
          PRIMARY KEY (guild_id, channel_id)
        )""")
        conn.commit()

        conn.execute("""CREATE TABLE IF NOT EXISTS restock_settings (
          guild_id INTEGER PRIMARY KEY, channel_id INTEGER NOT NULL
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS restock_role_settings (
          guild_id INTEGER PRIMARY KEY, role_id INTEGER NOT NULL
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS restock_history (
          id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL,
          channel_id INTEGER NOT NULL, message_id INTEGER,
          product TEXT NOT NULL, duration TEXT NOT NULL, price TEXT NOT NULL,
          restocked_by INTEGER NOT NULL, created_at REAL NOT NULL
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS moderator_action_stats (
          guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
          command_name TEXT NOT NULL, uses INTEGER NOT NULL DEFAULT 0,
          last_used REAL NOT NULL,
          PRIMARY KEY (guild_id, user_id, command_name)
        )""")
        conn.commit()
        conn.execute("""CREATE TABLE IF NOT EXISTS command_usage_stats (
          guild_id INTEGER NOT NULL,
          user_id INTEGER NOT NULL,
          command_name TEXT NOT NULL,
          uses INTEGER NOT NULL DEFAULT 0,
          last_used REAL NOT NULL,
          PRIMARY KEY (guild_id, user_id, command_name)
        )""")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_command_usage_guild_uses ON command_usage_stats(guild_id, uses DESC)")
        conn.commit()

        # Per-server shortcuts for existing prefix commands.
        conn.execute("""CREATE TABLE IF NOT EXISTS custom_command_aliases (
          guild_id INTEGER NOT NULL,
          alias TEXT NOT NULL COLLATE NOCASE,
          target_command TEXT NOT NULL,
          created_by INTEGER NOT NULL,
          created_at REAL NOT NULL,
          PRIMARY KEY (guild_id, alias)
        )""")
        conn.commit()

        # Per-server command locks. Locked commands remain available to the Main Owner
        # and Discord administrators so they can always restore access.
        conn.execute("""CREATE TABLE IF NOT EXISTS locked_commands (
          guild_id INTEGER NOT NULL,
          command_name TEXT NOT NULL COLLATE NOCASE,
          locked_by INTEGER NOT NULL,
          locked_at REAL NOT NULL,
          PRIMARY KEY (guild_id, command_name)
        )""")
        conn.commit()

        # Persistent AI assistant enabled/disabled status per server & per channel/category.
        conn.execute("""CREATE TABLE IF NOT EXISTS ai_settings (
          guild_id INTEGER PRIMARY KEY,
          enabled INTEGER NOT NULL DEFAULT 1,
          photo_enabled INTEGER NOT NULL DEFAULT 1
        )""")
        _ensure_column(conn, "ai_settings", "photo_enabled", "INTEGER NOT NULL DEFAULT 1")
        conn.execute("""CREATE TABLE IF NOT EXISTS ai_disabled_targets (
          guild_id INTEGER NOT NULL,
          target_id INTEGER NOT NULL,
          target_kind TEXT NOT NULL DEFAULT 'channel',
          PRIMARY KEY (guild_id, target_id)
        )""")
        conn.commit()

        conn.execute("""CREATE TABLE IF NOT EXISTS shop_orders (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          guild_id INTEGER NOT NULL, customer_id INTEGER NOT NULL,
          channel_id INTEGER NOT NULL, message_id INTEGER,
          item TEXT NOT NULL, budget TEXT NOT NULL,
          status TEXT NOT NULL DEFAULT 'Pending',
          created_at REAL NOT NULL
        )""")
        conn.commit()

        conn.execute("""CREATE TABLE IF NOT EXISTS shop_inventory (
          guild_id INTEGER NOT NULL, product TEXT NOT NULL COLLATE NOCASE,
          quantity INTEGER NOT NULL DEFAULT 0, price TEXT, updated_by INTEGER,
          updated_at REAL NOT NULL, PRIMARY KEY (guild_id, product)
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS shop_blacklist (
          guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
          reason TEXT NOT NULL, added_by INTEGER NOT NULL, created_at REAL NOT NULL,
          PRIMARY KEY (guild_id, user_id)
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS shop_payments (
          id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL,
          order_id INTEGER NOT NULL, customer_id INTEGER NOT NULL,
          amount REAL NOT NULL, currency TEXT NOT NULL, method TEXT NOT NULL,
          reference TEXT, recorded_by INTEGER NOT NULL, created_at REAL NOT NULL
        )""")
        conn.commit()

        # Order completion follow-up workflow columns (safe for existing databases).
        for _col, _decl in [
            ("completed_by", "INTEGER"),
            ("followup_state", "TEXT NOT NULL DEFAULT 'none'"),
            ("claimed_by", "INTEGER"),
            ("pending_transfer_to", "INTEGER"),
        ]:
            _ensure_column(conn, "shop_orders", _col, _decl)

        conn.execute("""CREATE TABLE IF NOT EXISTS order_ticket_staff (
          channel_id INTEGER PRIMARY KEY, staff_id INTEGER NOT NULL, order_id INTEGER NOT NULL
        )""")
        conn.commit()

        conn.execute(f"""CREATE TABLE IF NOT EXISTS ticket_settings (
          guild_id INTEGER PRIMARY KEY, category_id INTEGER, ping_role_id INTEGER,
          view_role_id INTEGER, claim_role_id INTEGER, welcome_text TEXT,
          panel_colour TEXT DEFAULT '{THEME_PANEL_DEFAULT_HEX}'
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS ticket_kind_categories (
          guild_id INTEGER NOT NULL, ticket_kind TEXT NOT NULL, category_id INTEGER NOT NULL,
          PRIMARY KEY (guild_id, ticket_kind)
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS ticket_ping_roles (
          guild_id INTEGER NOT NULL, ticket_kind TEXT NOT NULL, role_id INTEGER NOT NULL,
          PRIMARY KEY (guild_id, ticket_kind, role_id)
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS ticket_activity (
          channel_id INTEGER PRIMARY KEY, guild_id INTEGER NOT NULL,
          last_activity REAL NOT NULL, alerted INTEGER NOT NULL DEFAULT 0
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS tickets (
          channel_id INTEGER PRIMARY KEY, guild_id INTEGER NOT NULL,
          owner_id INTEGER NOT NULL, kind TEXT NOT NULL, claimed_by INTEGER
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS mass_vacation_snapshots (
          guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, role_ids TEXT NOT NULL,
          PRIMARY KEY (guild_id, user_id)
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS vacation_snapshots (
          guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, role_ids TEXT NOT NULL,
          PRIMARY KEY (guild_id, user_id)
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS reaction_roles (
          guild_id INTEGER NOT NULL, channel_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
          emoji TEXT NOT NULL, role_id INTEGER NOT NULL,
          PRIMARY KEY (guild_id, message_id, emoji)
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS guild_settings (
          guild_id INTEGER PRIMARY KEY, prefix TEXT, brand_name TEXT, footer_text TEXT,
          modlog_channel_id INTEGER, welcome_channel_id INTEGER, welcome_message TEXT
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS welcome_preferences (
          guild_id INTEGER PRIMARY KEY, enabled INTEGER NOT NULL DEFAULT 1, banner_style INTEGER NOT NULL DEFAULT 1
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS ticket_banners (
          guild_id INTEGER PRIMARY KEY, image_url TEXT NOT NULL
        )""")
        conn.commit()

        conn.execute("""CREATE TABLE IF NOT EXISTS stupid_messages (
          guild_id INTEGER PRIMARY KEY, message TEXT NOT NULL
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS role_messages (
          guild_id INTEGER PRIMARY KEY, message TEXT NOT NULL
        )""")
        conn.commit()

        conn.execute("""CREATE TABLE IF NOT EXISTS number_guess_games (
          guild_id INTEGER NOT NULL, channel_id INTEGER NOT NULL,
          answer INTEGER NOT NULL, minimum INTEGER NOT NULL, maximum INTEGER NOT NULL,
          started_by INTEGER NOT NULL, started_at REAL NOT NULL,
          PRIMARY KEY (guild_id, channel_id)
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS number_guess_scores (
          guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, wins INTEGER NOT NULL DEFAULT 0,
          PRIMARY KEY (guild_id, user_id)
        )""")
        conn.commit()

        conn.execute("""CREATE TABLE IF NOT EXISTS lockdown_snapshots (
          guild_id INTEGER PRIMARY KEY, overwrites_json TEXT NOT NULL, created_at REAL NOT NULL
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS edited_message_cache (
          channel_id INTEGER NOT NULL, message_id INTEGER NOT NULL, author_id INTEGER NOT NULL,
          before_content TEXT NOT NULL, edited_at REAL NOT NULL,
          PRIMARY KEY(channel_id,message_id)
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS ticket_staff_activity (
          channel_id INTEGER NOT NULL, user_id INTEGER NOT NULL, last_activity REAL NOT NULL,
          PRIMARY KEY(channel_id,user_id)
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS ticket_hold (
          channel_id INTEGER PRIMARY KEY, staff_id INTEGER NOT NULL, created_at REAL NOT NULL
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS ticket_alert_history (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          guild_id INTEGER NOT NULL,
          channel_id INTEGER NOT NULL,
          customer_id INTEGER NOT NULL,
          staff_id INTEGER NOT NULL,
          reminder TEXT NOT NULL,
          sent_at REAL NOT NULL,
          alert_message_id INTEGER,
          replied_at REAL,
          reply_message_id INTEGER
        )""")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_ticket_alert_pending ON ticket_alert_history(channel_id, replied_at)")
        conn.execute("""CREATE TABLE IF NOT EXISTS ticket_staff_performance_settings (
          guild_id INTEGER PRIMARY KEY, enabled INTEGER NOT NULL DEFAULT 1
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS ticket_staff_performance_events (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          guild_id INTEGER NOT NULL,
          channel_id INTEGER NOT NULL,
          staff_id INTEGER NOT NULL,
          event_type TEXT NOT NULL,
          created_at REAL NOT NULL,
          ticket_created_at REAL NOT NULL
        )""")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_ticket_staff_perf ON ticket_staff_performance_events(guild_id, staff_id, created_at)")
        conn.execute("""CREATE TABLE IF NOT EXISTS ticket_config (
          guild_id INTEGER PRIMARY KEY, ticket_limit INTEGER NOT NULL DEFAULT 1,
          limit_enabled INTEGER NOT NULL DEFAULT 1, log_channel_id INTEGER,
          autorole_id INTEGER
        )""")
        conn.commit()

        conn.execute("""CREATE TABLE IF NOT EXISTS action_log_channels (
          guild_id INTEGER PRIMARY KEY, moderation_channel_id INTEGER, role_channel_id INTEGER
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS activity_config (
          guild_id INTEGER PRIMARY KEY, enabled INTEGER NOT NULL DEFAULT 1, cooldown_seconds INTEGER NOT NULL DEFAULT 5
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS activity_stats (
          guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
          xp INTEGER NOT NULL DEFAULT 0, messages INTEGER NOT NULL DEFAULT 0, last_xp_at REAL NOT NULL DEFAULT 0,
          PRIMARY KEY (guild_id, user_id)
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS activity_roles (
          guild_id INTEGER NOT NULL, role_id INTEGER NOT NULL, min_xp INTEGER NOT NULL, role_name TEXT NOT NULL,
          PRIMARY KEY (guild_id, role_id)
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS error_alert_config (
          id INTEGER PRIMARY KEY CHECK (id=1),
          enabled INTEGER NOT NULL DEFAULT 1,
          owner_id INTEGER NOT NULL DEFAULT 1390380473913573426
        )""")
        conn.commit()

        # Guess game upgrades: multi-round sessions and persisted per-user guess cooldowns.
        _ensure_column(conn, "number_guess_games", "rounds_total", "INTEGER NOT NULL DEFAULT 1")
        _ensure_column(conn, "number_guess_games", "rounds_played", "INTEGER NOT NULL DEFAULT 0")
        conn.execute("""CREATE TABLE IF NOT EXISTS number_guess_points (
          guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, points INTEGER NOT NULL DEFAULT 0,
          PRIMARY KEY (guild_id, user_id)
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS number_guess_daily (
          guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, game_date TEXT NOT NULL,
          points INTEGER NOT NULL DEFAULT 0, wins INTEGER NOT NULL DEFAULT 0,
          PRIMARY KEY (guild_id, user_id, game_date)
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS number_guess_cooldowns (
          guild_id INTEGER NOT NULL, channel_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
          last_guess REAL NOT NULL,
          PRIMARY KEY (guild_id, channel_id, user_id)
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS number_guess_wins (
          guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, game_date TEXT NOT NULL
        )""")
        conn.commit()

        # Permanent, append-only audit history.
        conn.execute("""CREATE TABLE IF NOT EXISTS nebula_audit_events (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          guild_id INTEGER NOT NULL,
          actor_id INTEGER,
          target_id INTEGER,
          category TEXT NOT NULL,
          action TEXT NOT NULL,
          details TEXT NOT NULL DEFAULT '',
          channel_id INTEGER,
          message_id INTEGER,
          created_at REAL NOT NULL
        )""")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_nebula_audit_guild_time ON nebula_audit_events(guild_id, created_at DESC)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_nebula_audit_guild_category ON nebula_audit_events(guild_id, category)")
        conn.commit()

        # Nebula Shop feature migrations.
        for _col, _decl in [
            ("assigned_staff_id", "INTEGER"),
            ("priority", "TEXT NOT NULL DEFAULT 'Normal'"),
            ("last_reminder_at", "REAL"),
            ("next_reminder_at", "REAL"),
            ("reminder_hours", "INTEGER NOT NULL DEFAULT 24"),
            ("cancel_reason", "TEXT"),
        ]:
            _ensure_column(conn, "shop_orders", _col, _decl)

        _ensure_column(conn, "tickets", "closed_reason", "TEXT")
        _ensure_column(conn, "tickets", "created_at", "REAL")
        _ensure_column(conn, "tickets", "feedback_score", "INTEGER")
        _ensure_column(conn, "tickets", "feedback_comment", "TEXT")

        conn.execute("""CREATE TABLE IF NOT EXISTS order_dm_preferences (
          guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
          enabled INTEGER NOT NULL DEFAULT 1,
          PRIMARY KEY(guild_id,user_id)
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS order_transfers (
          order_id INTEGER PRIMARY KEY, from_staff INTEGER NOT NULL,
          to_staff INTEGER NOT NULL, requested_at REAL NOT NULL,
          expires_at REAL NOT NULL, status TEXT NOT NULL DEFAULT 'Pending'
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS order_feedback (
          order_id INTEGER PRIMARY KEY, guild_id INTEGER NOT NULL,
          customer_id INTEGER NOT NULL, staff_id INTEGER,
          score INTEGER NOT NULL, comment TEXT, created_at REAL NOT NULL
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS ticket_feedback (
          channel_id INTEGER PRIMARY KEY, guild_id INTEGER NOT NULL,
          owner_id INTEGER NOT NULL, score INTEGER NOT NULL,
          comment TEXT, created_at REAL NOT NULL
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS ticket_ping_cooldowns (
          channel_id INTEGER PRIMARY KEY, last_ping REAL NOT NULL
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS shop_promo_rules (
          guild_id INTEGER NOT NULL, promoter_role_id INTEGER NOT NULL,
          max_role_id INTEGER NOT NULL,
          PRIMARY KEY(guild_id,promoter_role_id)
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS bot_log_channels (
          guild_id INTEGER NOT NULL, kind TEXT NOT NULL, channel_id INTEGER NOT NULL,
          PRIMARY KEY(guild_id,kind)
        )""")

        # Persistent Tic Tac Toe player records and settings.
        conn.execute("""CREATE TABLE IF NOT EXISTS ttt_player_stats (
          guild_id INTEGER NOT NULL,
          user_id INTEGER NOT NULL,
          wins INTEGER NOT NULL DEFAULT 0,
          losses INTEGER NOT NULL DEFAULT 0,
          draws INTEGER NOT NULL DEFAULT 0,
          current_streak INTEGER NOT NULL DEFAULT 0,
          best_streak INTEGER NOT NULL DEFAULT 0,
          PRIMARY KEY (guild_id, user_id)
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS ttt_settings (
          guild_id INTEGER PRIMARY KEY,
          enabled INTEGER NOT NULL DEFAULT 1
        )""")
        # Persistent per-(channel, user) AI rolling conversation history (aiosqlite).
        conn.execute("""CREATE TABLE IF NOT EXISTS ai_chat_history (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          guild_id INTEGER,
          channel_id INTEGER NOT NULL,
          user_id INTEGER NOT NULL,
          role TEXT NOT NULL,
          content TEXT NOT NULL,
          created_at REAL NOT NULL
        )""")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_ai_chat_history_lookup "
            "ON ai_chat_history(channel_id, user_id, id DESC)"
        )
        conn.commit()


DB_PATH = resolve_db_path()
db = open_connection(DB_PATH)
init_database(db)


def ensure_database_ready() -> sqlite3.Connection:
    """Reopen and initialize SQLite when BOT_DB_PATH, CWD, or connection state changes."""
    global DB_PATH, db
    with _DB_LOCK:
        target = resolve_db_path()
        needs_reopen = target != DB_PATH
        if not needs_reopen:
            try:
                db.execute("PRAGMA schema_version").fetchone()
            except sqlite3.Error:
                needs_reopen = True
        if needs_reopen:
            try:
                db.close()
            except sqlite3.Error:
                pass
            DB_PATH = target
            db = open_connection(DB_PATH)
            init_database(db)
        return db


async def db_run(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Run a database callable off the asyncio event loop under the DB thread lock."""
    def _locked() -> Any:
        with _DB_LOCK:
            return fn(db, *args, **kwargs)
    return await asyncio.to_thread(_locked)


async def db_execute(sql: str, params: tuple[Any, ...] = (), *, commit: bool = False) -> int:
    def _op(conn: sqlite3.Connection) -> int:
        cur = conn.execute(sql, params)
        if commit:
            conn.commit()
        return cur.lastrowid or 0
    return await db_run(_op)


async def db_fetchone(sql: str, params: tuple[Any, ...] = ()) -> Any:
    return await db_run(lambda conn: conn.execute(sql, params).fetchone())


async def db_fetchall(sql: str, params: tuple[Any, ...] = ()) -> list[Any]:
    return await db_run(lambda conn: conn.execute(sql, params).fetchall())


async def db_commit() -> None:
    await db_run(lambda conn: conn.commit())


# -------------------- Async aiosqlite AI chat history --------------------

AI_CHAT_HISTORY_MAX_TURNS = 10


async def _open_ai_history_db(target_path: str) -> aiosqlite.Connection:
    conn = await aiosqlite.connect(target_path, timeout=30.0)
    await conn.execute("PRAGMA journal_mode=WAL;")
    await conn.execute("PRAGMA busy_timeout=5000;")
    await conn.execute("""CREATE TABLE IF NOT EXISTS ai_chat_history (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      guild_id INTEGER,
      channel_id INTEGER NOT NULL,
      user_id INTEGER NOT NULL,
      role TEXT NOT NULL,
      content TEXT NOT NULL,
      created_at REAL NOT NULL
    )""")
    await conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ai_chat_history_lookup "
        "ON ai_chat_history(channel_id, user_id, id DESC)"
    )
    return conn


async def get_ai_chat_history(
    channel_id: Optional[int],
    user_id: Optional[int],
    limit_turns: int = AI_CHAT_HISTORY_MAX_TURNS,
) -> list[dict[str, str]]:
    """Return up to the last `limit_turns` user/model turns chronologically from aiosqlite."""
    if not channel_id or not user_id or limit_turns <= 0:
        return []
    ensure_database_ready()
    max_rows = int(limit_turns) * 2
    async with aiosqlite.connect(DB_PATH, timeout=30.0) as conn:
        await conn.execute("PRAGMA busy_timeout=5000;")
        try:
            async with conn.execute(
                "SELECT role, content FROM ai_chat_history "
                "WHERE channel_id=? AND user_id=? ORDER BY id DESC LIMIT ?",
                (int(channel_id), int(user_id), max_rows),
            ) as cursor:
                rows = await cursor.fetchall()
        except sqlite3.OperationalError:
            return []
    rows.reverse()
    out: list[dict[str, str]] = []
    for role, content in rows:
        norm_role = "model" if str(role).casefold() in {"model", "assistant"} else "user"
        text = str(content or "").strip()
        if text:
            out.append({"role": norm_role, "content": text})
    return out


async def append_ai_chat_turn(
    guild_id: Optional[int],
    channel_id: Optional[int],
    user_id: Optional[int],
    user_content: str,
    assistant_content: str,
    max_turns: int = AI_CHAT_HISTORY_MAX_TURNS,
) -> None:
    """Persist one (user, model) turn and retain only the latest `max_turns` turns."""
    if not channel_id or not user_id:
        return
    u_text = str(user_content or "").strip()[:1200]
    a_text = str(assistant_content or "").strip()[:2000]
    if not u_text and not a_text:
        return
    ensure_database_ready()
    now = time.time()
    keep_rows = max(2, int(max_turns) * 2)
    conn = await _open_ai_history_db(DB_PATH)
    try:
        if u_text:
            await conn.execute(
                "INSERT INTO ai_chat_history (guild_id, channel_id, user_id, role, content, created_at) "
                "VALUES (?, ?, ?, 'user', ?, ?)",
                (int(guild_id) if guild_id is not None else None, int(channel_id), int(user_id), u_text, now),
            )
        if a_text:
            await conn.execute(
                "INSERT INTO ai_chat_history (guild_id, channel_id, user_id, role, content, created_at) "
                "VALUES (?, ?, ?, 'model', ?, ?)",
                (int(guild_id) if guild_id is not None else None, int(channel_id), int(user_id), a_text, now + 0.0001),
            )
        await conn.execute(
            "DELETE FROM ai_chat_history WHERE channel_id=? AND user_id=? AND id NOT IN ("
            "  SELECT id FROM ai_chat_history WHERE channel_id=? AND user_id=? ORDER BY id DESC LIMIT ?"
            ")",
            (int(channel_id), int(user_id), int(channel_id), int(user_id), keep_rows),
        )
        await conn.commit()
    finally:
        await conn.close()


async def clear_ai_chat_history(channel_id: Optional[int], user_id: Optional[int]) -> int:
    """Clear stored AI chat history for one (channel_id, user_id) pair via aiosqlite."""
    if not channel_id or not user_id:
        return 0
    ensure_database_ready()
    conn = await _open_ai_history_db(DB_PATH)
    try:
        cursor = await conn.execute(
            "DELETE FROM ai_chat_history WHERE channel_id=? AND user_id=?",
            (int(channel_id), int(user_id)),
        )
        deleted = int(cursor.rowcount or 0)
        await conn.commit()
        return deleted
    finally:
        await conn.close()


# -------------------- Shared database queries --------------------

def configured_roles(guild_id: int, command_name: str) -> set[int]:
    rows = db.execute(
        "SELECT role_id FROM command_roles WHERE guild_id=? AND command_name=?",
        (guild_id, command_name.lower()),
    ).fetchall()
    return {row[0] for row in rows}


def set_command_role(guild_id: int, command_name: str, role_id: int) -> None:
    db.execute(
        "INSERT OR IGNORE INTO command_roles VALUES (?, ?, ?)",
        (guild_id, command_name.lower(), role_id),
    )
    db.commit()


def remove_command_role(guild_id: int, command_name: str, role_id: int) -> None:
    db.execute(
        "DELETE FROM command_roles WHERE guild_id=? AND command_name=? AND role_id=?",
        (guild_id, command_name.lower(), role_id),
    )
    db.commit()


def clear_command_roles(guild_id: int, command_name: str) -> None:
    db.execute(
        "DELETE FROM command_roles WHERE guild_id=? AND command_name=?",
        (guild_id, command_name.lower()),
    )
    db.commit()


def clear_all_permissions(guild_id: int) -> None:
    db.execute("DELETE FROM command_roles WHERE guild_id=?", (guild_id,))
    db.commit()


def ai_server_is_enabled(guild_id: Optional[int]) -> bool:
    if not guild_id:
        return True
    row = db.execute(
        "SELECT enabled FROM ai_settings WHERE guild_id=?",
        (guild_id,),
    ).fetchone()
    return bool(row[0]) if row else True


def ai_channel_is_disabled(guild_id: Optional[int], channel: Any) -> bool:
    if not guild_id or channel is None:
        return False
    candidate_ids = set()
    for cid in (
        getattr(channel, "id", None),
        getattr(channel, "parent_id", None),
        getattr(channel, "category_id", None),
        getattr(getattr(channel, "category", None), "id", None),
        getattr(getattr(channel, "parent", None), "category_id", None),
    ):
        if cid:
            candidate_ids.add(int(cid))
    if not candidate_ids:
        return False
    placeholders = ",".join("?" for _ in candidate_ids)
    row = db.execute(
        f"SELECT 1 FROM ai_disabled_targets WHERE guild_id=? AND target_id IN ({placeholders}) LIMIT 1",
        (guild_id, *sorted(candidate_ids)),
    ).fetchone()
    return row is not None


def ai_is_enabled(guild_id: Optional[int], channel: Any = None) -> bool:
    if not ai_server_is_enabled(guild_id):
        return False
    if channel is not None and ai_channel_is_disabled(guild_id, channel):
        return False
    return True


def set_ai_enabled(guild_id: int, enabled: bool) -> None:
    db.execute(
        "INSERT INTO ai_settings (guild_id, enabled) VALUES (?, ?) "
        "ON CONFLICT(guild_id) DO UPDATE SET enabled=excluded.enabled",
        (guild_id, 1 if enabled else 0),
    )
    db.commit()


def ai_photo_is_enabled(guild_id: Optional[int]) -> bool:
    if not guild_id:
        return True
    row = db.execute(
        "SELECT photo_enabled FROM ai_settings WHERE guild_id=?",
        (guild_id,),
    ).fetchone()
    if not row or row[0] is None:
        return True
    return bool(row[0])


def set_ai_photo_enabled(guild_id: int, enabled: bool) -> None:
    db.execute(
        "INSERT INTO ai_settings (guild_id, enabled, photo_enabled) VALUES (?, 1, ?) "
        "ON CONFLICT(guild_id) DO UPDATE SET photo_enabled=excluded.photo_enabled",
        (guild_id, 1 if enabled else 0),
    )
    db.commit()


def set_ai_target_disabled(guild_id: int, target_id: int, target_kind: str, disabled: bool) -> None:
    if disabled:
        db.execute(
            "INSERT INTO ai_disabled_targets (guild_id, target_id, target_kind) VALUES (?, ?, ?) "
            "ON CONFLICT(guild_id, target_id) DO UPDATE SET target_kind=excluded.target_kind",
            (guild_id, int(target_id), str(target_kind)),
        )
    else:
        db.execute(
            "DELETE FROM ai_disabled_targets WHERE guild_id=? AND target_id=?",
            (guild_id, int(target_id)),
        )
    db.commit()


def clear_ai_disabled_targets(guild_id: int) -> None:
    db.execute("DELETE FROM ai_disabled_targets WHERE guild_id=?", (guild_id,))
    db.commit()


def get_ai_disabled_targets(guild_id: int) -> list[tuple[int, str]]:
    rows = db.execute(
        "SELECT target_id, target_kind FROM ai_disabled_targets WHERE guild_id=? ORDER BY target_kind, target_id",
        (guild_id,),
    ).fetchall()
    return [(int(r[0]), str(r[1])) for r in rows]


def ticket_settings(guild_id: int):
    row = db.execute(
        "SELECT category_id,ping_role_id,view_role_id,claim_role_id,welcome_text,panel_colour FROM ticket_settings WHERE guild_id=?",
        (guild_id,),
    ).fetchone()
    return row or (None, None, None, None, "Welcome! Staff will be with you shortly.", THEME_PANEL_DEFAULT_HEX)


def ticket_category_id(guild_id: int, kind: str) -> Optional[int]:
    row = db.execute(
        "SELECT category_id FROM ticket_kind_categories WHERE guild_id=? AND ticket_kind=?",
        (guild_id, kind),
    ).fetchone()
    if row and row[0]:
        return row[0]
    return ticket_settings(guild_id)[0]


def ticket_ping_role_ids(guild_id: int, kind: str) -> list[int]:
    rows = db.execute(
        "SELECT role_id FROM ticket_ping_roles WHERE guild_id=? AND ticket_kind=?",
        (guild_id, kind),
    ).fetchall()
    role_ids = [row[0] for row in rows]
    fallback = ticket_settings(guild_id)[1]
    if not role_ids and fallback:
        role_ids.append(fallback)
    return role_ids


def ticket_performance_enabled(guild_id: int) -> bool:
    row = db.execute(
        "SELECT enabled FROM ticket_staff_performance_settings WHERE guild_id=?",
        (guild_id,),
    ).fetchone()
    return bool(row[0]) if row else True


def record_ticket_performance(
    guild_id: int, channel_id: int, staff_id: int, event_type: str, ticket_created_at: float
) -> None:
    if not ticket_performance_enabled(guild_id):
        return
    db.execute(
        "INSERT INTO ticket_staff_performance_events(guild_id,channel_id,staff_id,event_type,created_at,ticket_created_at) "
        "VALUES (?,?,?,?,?,?)",
        (guild_id, channel_id, staff_id, event_type, time.time(), ticket_created_at),
    )
    db.commit()


def ticket_performance_period(period: str):
    now = time.time()
    normalized = (period or "all").casefold()
    if normalized in {"week", "weekly"}:
        return now - 7 * 86400, "Last 7 days"
    if normalized in {"month", "monthly"}:
        return now - 30 * 86400, "Last 30 days"
    if normalized in {"all", "alltime", "all-time"}:
        return 0, "All time"
    return None, None


def ticket_staff_metrics(guild_id: int, staff_id: int, since: float = 0):
    rows = db.execute(
        "SELECT channel_id,staff_id,event_type,created_at,ticket_created_at FROM ticket_staff_performance_events "
        "WHERE guild_id=? AND created_at>=? ORDER BY created_at",
        (guild_id, since),
    ).fetchall()
    own_rows = [row for row in rows if row[1] == staff_id]
    claimed = len({channel for channel, _, event, *_ in own_rows if event == "claim"})
    completed = len({channel for channel, _, event, *_ in own_rows if event == "closed"})
    replies = sum(1 for _, _, event, *_ in own_rows if event == "reply")
    first_by_ticket = {}
    for channel_id, event_staff_id, event_type, created_at, ticket_created_at in rows:
        if event_type == "reply" and channel_id not in first_by_ticket:
            first_by_ticket[channel_id] = (event_staff_id, max(0.0, created_at - ticket_created_at))
    first_response_times = [duration for first_staff_id, duration in first_by_ticket.values() if first_staff_id == staff_id]
    avg_first = (sum(first_response_times) / len(first_response_times)) if first_response_times else None
    return claimed, completed, replies, avg_first, len(first_response_times)


def _get_error_alert_settings() -> tuple[bool, int]:
    row = db.execute("SELECT enabled, owner_id FROM error_alert_config WHERE id=1").fetchone()
    if not row:
        return True, ERROR_ALERT_DEFAULT_OWNER_ID
    return bool(row[0]), int(row[1] or ERROR_ALERT_DEFAULT_OWNER_ID)


def _set_error_alert_enabled(enabled: bool) -> None:
    _, owner_id = _get_error_alert_settings()
    db.execute(
        "INSERT INTO error_alert_config (id, enabled, owner_id) VALUES (1, ?, ?) "
        "ON CONFLICT(id) DO UPDATE SET enabled=excluded.enabled",
        (1 if enabled else 0, owner_id),
    )
    db.commit()


def _run_scheduled_sqlite_backup(keep: int = 7) -> str:
    backup_dir = os.path.join(os.path.dirname(DB_PATH), ".nebula_backups")
    os.makedirs(backup_dir, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    dest_path = os.path.join(backup_dir, f"moderation-{stamp}.sqlite3")
    with _DB_LOCK:
        src_conn = sqlite3.connect(DB_PATH, timeout=30.0)
        dst_conn = sqlite3.connect(dest_path)
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
            src_conn.close()
    backups = sorted(
        f for f in os.listdir(backup_dir)
        if f.startswith("moderation-") and f.endswith(".sqlite3")
    )
    while len(backups) > keep:
        oldest = backups.pop(0)
        try:
            os.remove(os.path.join(backup_dir, oldest))
        except OSError:
            pass
    return dest_path
