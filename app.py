import asyncio
import base64
import hashlib
import time
import hmac
import json
import logging
import os
import re
import random
import sqlite3
import tempfile
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from pathlib import Path
from typing import Any, Literal, Optional

import httpx
from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("telegram_photo_picker")

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.getenv("DATA_DIR", str(BASE_DIR / "data")))
UPLOADS_DIR = DATA_DIR / "uploads"
AUDIO_DIR = DATA_DIR / "audio"
DB_PATH = DATA_DIR / "photos.db"
STATIC_DIR = BASE_DIR / "static"

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TARGET_CHAT_ID = os.getenv("TARGET_CHAT_ID", "").strip()
ADMIN_CHAT_ID = os.getenv("ADMIN_CHAT_ID", "").strip()
ALLOWED_UPLOADER_IDS = {
    uid.strip()
    for uid in os.getenv("ALLOWED_UPLOADER_IDS", "").split(",")
    if uid.strip()
}
DISABLE_POLLING = os.getenv("DISABLE_POLLING", "0") == "1"
WEB_PASSWORD = os.getenv("WEB_PASSWORD", "").strip()
IGLOO_CLIENT_ID = (os.getenv("IGLOO_CLIENT_ID") or os.getenv("CLIENT_ID") or "").strip()
IGLOO_CLIENT_SECRET = (os.getenv("IGLOO_CLIENT_SECRET") or os.getenv("CLIENT_SECRET") or "").strip()
IGLOO_DEFAULT_DEVICE_ID = (os.getenv("IGLOO_DEVICE_ID") or os.getenv("DEVICE_ID") or "").strip()
SESSION_COOKIE_NAME = "tpp_session"
_SESSION_SECRET = (
    os.getenv("SESSION_SECRET", "").strip()
    or hashlib.sha256(f"{WEB_PASSWORD}:{TELEGRAM_BOT_TOKEN}:tpp".encode()).hexdigest()
)

RARITY_ORDER = ("basic", "uncommon", "rare")
RARITY_LABELS = {"basic": "Basic", "uncommon": "Uncommon", "rare": "Rare"}

DEFAULT_SETTINGS = {
    "clothing_points": "0",
    "verification_points": "1",
    "reroll_cost": "2",
    "reward_cost_increment": "5",
    "weight_basic": "65",
    "weight_uncommon": "25",
    "weight_rare": "10",
    "gamble_cost": "5",
    "gamble_base_chance": "70",
    "gamble_chance_decay": "15",
    "gamble_min_chance": "10",
    "quest_completion_bonus": "5",
    "quest_send_hour_et": "6",
    "nudge_enabled": "1",
    "nudge_hour_et": "18",
    "streak_3_bonus": "5",
    "streak_7_bonus": "10",
}

DEFAULT_TEXT_SETTINGS = {
    "nudge_message": "Hey! Just a quick reminder that you still have tasks left on today's quest — finish them before 6 AM Eastern to earn your bonus points!",
}

STARTER_REWARDS = [
    ("Pick Tonight's Movie", "Choose what we watch next", 15, "basic"),
    ("Playlist DJ", "Control the music for the day", 10, "basic"),
    ("Snack Run", "Pick a favorite snack next store trip", 12, "basic"),
    ("Coffee or Drink Treat", "A coffee, boba, or favorite drink on me", 20, "uncommon"),
    ("Skip a Chore Pass", "Trade in to skip one household chore", 25, "uncommon"),
    ("Favorite Takeout Meal", "Pick dinner from your favorite spot", 40, "rare"),
    ("Mystery Small Gift", "A surprise small treat or item", 35, "rare"),
]


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


DEFAULT_USER_TIMEZONE = "America/New_York"


def get_eastern_tz():
    try:
        return ZoneInfo(DEFAULT_USER_TIMEZONE)
    except Exception:
        return timezone(timedelta(hours=-5))


def get_user_tz(tz_name: Optional[str] = None):
    cleaned = (tz_name or "").strip()
    if cleaned:
        try:
            return ZoneInfo(cleaned)
        except Exception:
            pass
    return get_eastern_tz()


def now_eastern() -> datetime:
    return datetime.now(get_eastern_tz())


def now_for_user(tz_name: Optional[str] = None, ref_dt: Optional[datetime] = None) -> datetime:
    tz = get_user_tz(tz_name)
    if ref_dt is not None:
        return ref_dt.astimezone(tz)
    return datetime.now(tz)


def today_eastern_str(ref_dt: Optional[datetime] = None) -> str:
    dt = ref_dt or now_eastern()
    return dt.strftime("%Y-%m-%d")


def current_quest_date_str(
    send_hour: int = 6, ref_dt: Optional[datetime] = None, tz_name: Optional[str] = None
) -> str:
    """Return the active quest date (YYYY-MM-DD) for the current 24h cycle anchored at send_hour in the user's timezone."""
    dt = now_for_user(tz_name, ref_dt) if tz_name else (ref_dt or now_eastern())
    if dt.hour < send_hour:
        dt = dt - timedelta(days=1)
    return dt.strftime("%Y-%m-%d")


def quest_window_for_date(
    quest_date_str: str, send_hour: int = 6, tz_name: Optional[str] = None
) -> tuple[str, str]:
    tz = get_user_tz(tz_name)
    d = datetime.strptime(quest_date_str, "%Y-%m-%d").date()
    start_local = datetime(d.year, d.month, d.day, send_hour, 0, 0, tzinfo=tz)
    next_d = d + timedelta(days=1)
    end_local = datetime(next_d.year, next_d.month, next_d.day, send_hour, 0, 0, tzinfo=tz)
    return (
        start_local.astimezone(timezone.utc).isoformat(timespec="seconds"),
        end_local.astimezone(timezone.utc).isoformat(timespec="seconds"),
    )


def today_local_str() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def get_db() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
    AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db() -> None:
    with get_db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS photos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                telegram_file_id TEXT,
                telegram_file_unique_id TEXT UNIQUE,
                local_filename TEXT NOT NULL,
                uploaded_by TEXT NOT NULL DEFAULT 'Local upload',
                uploader_user_id TEXT DEFAULT '',
                uploader_username TEXT DEFAULT '',
                caption TEXT DEFAULT '',
                uploaded_at TEXT NOT NULL,
                last_selected_at TEXT,
                times_selected INTEGER NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS selections (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                photo_id INTEGER NOT NULL,
                selected_at TEXT NOT NULL,
                selected_date TEXT NOT NULL,
                caption_sent TEXT DEFAULT '',
                recipient_chat_id TEXT NOT NULL,
                FOREIGN KEY (photo_id) REFERENCES photos(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS bot_state (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS users (
                telegram_user_id TEXT PRIMARY KEY,
                chat_id TEXT NOT NULL,
                display_name TEXT NOT NULL,
                username TEXT DEFAULT '',
                points INTEGER NOT NULL DEFAULT 0,
                pending_upload_mode TEXT,
                current_reward_choices TEXT,
                gamble_success_streak INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS rewards (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                description TEXT DEFAULT '',
                cost INTEGER NOT NULL DEFAULT 10,
                base_cost INTEGER NOT NULL DEFAULT 10,
                times_redeemed INTEGER NOT NULL DEFAULT 0,
                rarity TEXT NOT NULL DEFAULT 'basic',
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS point_transactions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                telegram_user_id TEXT NOT NULL,
                delta INTEGER NOT NULL,
                reason TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS reward_redemptions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                telegram_user_id TEXT NOT NULL,
                reward_id INTEGER,
                reward_title TEXT NOT NULL,
                cost INTEGER NOT NULL,
                redeemed_at TEXT NOT NULL,
                fulfilled INTEGER NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS submissions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                telegram_user_id TEXT NOT NULL,
                submission_type TEXT NOT NULL,
                local_filename TEXT NOT NULL,
                caption TEXT DEFAULT '',
                points_awarded INTEGER NOT NULL DEFAULT 0,
                pending_points INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'approved',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS user_reward_prices (
                telegram_user_id TEXT NOT NULL,
                reward_id INTEGER NOT NULL,
                cost INTEGER NOT NULL,
                base_cost INTEGER NOT NULL,
                times_redeemed INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (telegram_user_id, reward_id),
                FOREIGN KEY (reward_id) REFERENCES rewards(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS praise_phrases (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                phrase TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS quest_categories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS quest_tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                category_id INTEGER NOT NULL,
                title TEXT NOT NULL,
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                FOREIGN KEY (category_id) REFERENCES quest_categories(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS daily_quests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                telegram_user_id TEXT NOT NULL,
                quest_date TEXT NOT NULL,
                window_start TEXT NOT NULL,
                window_end TEXT NOT NULL,
                bonus_awarded INTEGER NOT NULL DEFAULT 0,
                streak_bonus_awarded INTEGER NOT NULL DEFAULT 0,
                nudge_sent INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                UNIQUE(telegram_user_id, quest_date)
            );

            CREATE TABLE IF NOT EXISTS daily_quest_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                quest_id INTEGER NOT NULL,
                category_id INTEGER,
                category_name TEXT NOT NULL,
                task_id INTEGER,
                task_title TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                submission_id INTEGER,
                submitted_at TEXT,
                approved_at TEXT,
                points_awarded INTEGER NOT NULL DEFAULT 0,
                FOREIGN KEY (quest_id) REFERENCES daily_quests(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS lockbox_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                telegram_user_id TEXT NOT NULL,
                device_id TEXT NOT NULL,
                reason TEXT DEFAULT 'Direct request',
                status TEXT NOT NULL DEFAULT 'pending',
                pin_code TEXT DEFAULT '',
                created_at TEXT NOT NULL,
                resolved_at TEXT
            );

            CREATE TABLE IF NOT EXISTS quest_task_audio (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id INTEGER NOT NULL,
                telegram_user_id TEXT NOT NULL DEFAULT '',
                local_filename TEXT NOT NULL,
                original_name TEXT NOT NULL,
                created_at TEXT NOT NULL,
                FOREIGN KEY (task_id) REFERENCES quest_tasks(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS admin_review_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                entity_type TEXT NOT NULL,
                entity_id INTEGER NOT NULL,
                admin_chat_id TEXT NOT NULL,
                message_id INTEGER NOT NULL,
                is_caption INTEGER NOT NULL DEFAULT 0,
                base_text TEXT NOT NULL DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS user_excluded_quest_categories (
                telegram_user_id TEXT NOT NULL,
                category_id INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY (telegram_user_id, category_id),
                FOREIGN KEY (category_id) REFERENCES quest_categories(id) ON DELETE CASCADE
            );
            """
        )

        reward_cols = {r[1] for r in conn.execute("PRAGMA table_info(rewards)").fetchall()}
        if "base_cost" not in reward_cols:
            conn.execute("ALTER TABLE rewards ADD COLUMN base_cost INTEGER NOT NULL DEFAULT 10")
            conn.execute("UPDATE rewards SET base_cost = cost")
        if "times_redeemed" not in reward_cols:
            conn.execute("ALTER TABLE rewards ADD COLUMN times_redeemed INTEGER NOT NULL DEFAULT 0")
        if "rarity" not in reward_cols:
            conn.execute("ALTER TABLE rewards ADD COLUMN rarity TEXT NOT NULL DEFAULT 'basic'")
        if "includes_lockbox_code" not in reward_cols:
            conn.execute("ALTER TABLE rewards ADD COLUMN includes_lockbox_code INTEGER NOT NULL DEFAULT 0")
        if "grants_streak_freeze" not in reward_cols:
            conn.execute("ALTER TABLE rewards ADD COLUMN grants_streak_freeze INTEGER NOT NULL DEFAULT 0")

        photo_cols = {r[1] for r in conn.execute("PRAGMA table_info(photos)").fetchall()}
        if "uploader_user_id" not in photo_cols:
            conn.execute("ALTER TABLE photos ADD COLUMN uploader_user_id TEXT DEFAULT ''")

        sub_cols = {r[1] for r in conn.execute("PRAGMA table_info(submissions)").fetchall()}
        if "status" not in sub_cols:
            conn.execute("ALTER TABLE submissions ADD COLUMN status TEXT NOT NULL DEFAULT 'approved'")
        if "pending_points" not in sub_cols:
            conn.execute("ALTER TABLE submissions ADD COLUMN pending_points INTEGER NOT NULL DEFAULT 0")

        if "quest_item_id" not in sub_cols:
            conn.execute("ALTER TABLE submissions ADD COLUMN quest_item_id INTEGER")
        if "category_name" not in sub_cols:
            conn.execute("ALTER TABLE submissions ADD COLUMN category_name TEXT DEFAULT ''")
        if "task_title" not in sub_cols:
            conn.execute("ALTER TABLE submissions ADD COLUMN task_title TEXT DEFAULT ''")

        user_cols = {r[1] for r in conn.execute("PRAGMA table_info(users)").fetchall()}
        if "gamble_success_streak" not in user_cols:
            conn.execute("ALTER TABLE users ADD COLUMN gamble_success_streak INTEGER NOT NULL DEFAULT 0")
        if "quests_enabled" not in user_cols:
            conn.execute("ALTER TABLE users ADD COLUMN quests_enabled INTEGER NOT NULL DEFAULT 0")
        if "quest_streak" not in user_cols:
            conn.execute("ALTER TABLE users ADD COLUMN quest_streak INTEGER NOT NULL DEFAULT 0")
        if "best_quest_streak" not in user_cols:
            conn.execute("ALTER TABLE users ADD COLUMN best_quest_streak INTEGER NOT NULL DEFAULT 0")
        if "last_completed_quest_date" not in user_cols:
            conn.execute("ALTER TABLE users ADD COLUMN last_completed_quest_date TEXT")
        if "lockbox_device_id" not in user_cols:
            conn.execute("ALTER TABLE users ADD COLUMN lockbox_device_id TEXT DEFAULT ''")
        if "lockbox_client_id" not in user_cols:
            conn.execute("ALTER TABLE users ADD COLUMN lockbox_client_id TEXT DEFAULT ''")
        if "lockbox_client_secret" not in user_cols:
            conn.execute("ALTER TABLE users ADD COLUMN lockbox_client_secret TEXT DEFAULT ''")
        if "pending_clothing_selection_at" not in user_cols:
            conn.execute("ALTER TABLE users ADD COLUMN pending_clothing_selection_at TEXT")
        if "is_admin" not in user_cols:
            conn.execute("ALTER TABLE users ADD COLUMN is_admin INTEGER NOT NULL DEFAULT 0")
        if "points_label" not in user_cols:
            conn.execute("ALTER TABLE users ADD COLUMN points_label TEXT NOT NULL DEFAULT ''")
        if "streak_freezes" not in user_cols:
            conn.execute("ALTER TABLE users ADD COLUMN streak_freezes INTEGER NOT NULL DEFAULT 0")
        if "clothing_upload_enabled" not in user_cols:
            conn.execute("ALTER TABLE users ADD COLUMN clothing_upload_enabled INTEGER NOT NULL DEFAULT 0")
        if "timezone" not in user_cols:
            conn.execute(f"ALTER TABLE users ADD COLUMN timezone TEXT NOT NULL DEFAULT '{DEFAULT_USER_TIMEZONE}'")

        dqi_cols = {r[1] for r in conn.execute("PRAGMA table_info(daily_quest_items)").fetchall()}
        if "is_bonus" not in dqi_cols:
            conn.execute("ALTER TABLE daily_quest_items ADD COLUMN is_bonus INTEGER NOT NULL DEFAULT 0")
        if "is_custom" not in dqi_cols:
            conn.execute("ALTER TABLE daily_quest_items ADD COLUMN is_custom INTEGER NOT NULL DEFAULT 0")
        if "audio_filename" not in dqi_cols:
            conn.execute("ALTER TABLE daily_quest_items ADD COLUMN audio_filename TEXT NOT NULL DEFAULT ''")
        if "audio_original_name" not in dqi_cols:
            conn.execute("ALTER TABLE daily_quest_items ADD COLUMN audio_original_name TEXT NOT NULL DEFAULT ''")
        if "audio_file_id" not in dqi_cols:
            conn.execute("ALTER TABLE daily_quest_items ADD COLUMN audio_file_id TEXT NOT NULL DEFAULT ''")

        qta_cols = {r[1] for r in conn.execute("PRAGMA table_info(quest_task_audio)").fetchall()}
        if "telegram_file_id" not in qta_cols:
            conn.execute("ALTER TABLE quest_task_audio ADD COLUMN telegram_file_id TEXT NOT NULL DEFAULT ''")

        for key, val in DEFAULT_SETTINGS.items():
            conn.execute(
                "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                (key, val),
            )
        for key, val in DEFAULT_TEXT_SETTINGS.items():
            conn.execute(
                "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                (key, val),
            )

        reward_count = conn.execute("SELECT COUNT(*) FROM rewards").fetchone()[0]
        if reward_count == 0:
            now = utc_now_iso()
            for title, desc, cost, rarity in STARTER_REWARDS:
                conn.execute(
                    "INSERT INTO rewards (title, description, cost, base_cost, times_redeemed, rarity, active, created_at) VALUES (?, ?, ?, ?, 0, ?, 1, ?)",
                    (title, desc, cost, cost, rarity, now),
                )
        has_freeze_reward = conn.execute(
            "SELECT 1 FROM rewards WHERE grants_streak_freeze = 1 LIMIT 1"
        ).fetchone()
        if not has_freeze_reward:
            conn.execute(
                """
                INSERT INTO rewards (title, description, cost, base_cost, times_redeemed, rarity, includes_lockbox_code, grants_streak_freeze, active, created_at)
                VALUES ('🧊 Streak Freeze', 'Automatically saves your quest streak if you miss a day', 10, 10, 0, 'basic', 0, 1, 1, ?)
                """,
                (utc_now_iso(),),
            )


def get_settings(conn: sqlite3.Connection) -> dict[str, int]:
    rows = conn.execute("SELECT key, value FROM settings").fetchall()
    data = {k: int(v) for k, v in DEFAULT_SETTINGS.items()}
    for r in rows:
        if r["key"] in data:
            try:
                data[r["key"]] = int(r["value"])
            except ValueError:
                pass
    return data


def get_text_setting(conn: sqlite3.Connection, key: str) -> str:
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    if row and row["value"] is not None:
        return str(row["value"])
    return DEFAULT_TEXT_SETTINGS.get(key, "")


def expire_overdue_quests(conn: sqlite3.Connection, now_utc: Optional[str] = None) -> int:
    """Mark pending items on expired quests (window_end <= now_utc) as 'expired'."""
    now_iso = now_utc or utc_now_iso()
    cur = conn.execute(
        """
        UPDATE daily_quest_items
        SET status = 'expired'
        WHERE status = 'pending'
          AND quest_id IN (SELECT id FROM daily_quests WHERE window_end <= ?)
        """,
        (now_iso,),
    )
    return cur.rowcount


def get_active_quest_items(
    conn: sqlite3.Connection, user_id: str, now_utc: Optional[str] = None
) -> tuple[Optional[sqlite3.Row], list[sqlite3.Row]]:
    now_iso = now_utc or utc_now_iso()
    quest = conn.execute(
        """
        SELECT * FROM daily_quests
        WHERE telegram_user_id = ? AND window_end > ?
        ORDER BY quest_date DESC, id DESC
        LIMIT 1
        """,
        (user_id, now_iso),
    ).fetchone()
    if not quest:
        return None, []
    items = conn.execute(
        "SELECT * FROM daily_quest_items WHERE quest_id = ? ORDER BY id ASC",
        (quest["id"],),
    ).fetchall()
    return quest, items


def pick_audio_for_task(
    conn: sqlite3.Connection, task_id: Optional[int], user_id: str
) -> tuple[str, str, str]:
    """Return (local_filename, telegram_file_id, original_name) for a user+task.
    Uses user-specific audio if any exists for that user, else picks randomly from the task's shared pool.
    """
    if not task_id:
        return "", "", ""
    user_rows = conn.execute(
        "SELECT local_filename, telegram_file_id, original_name FROM quest_task_audio WHERE task_id = ? AND telegram_user_id = ?",
        (task_id, str(user_id)),
    ).fetchall()
    if user_rows:
        pick = random.choice(user_rows)
        return pick["local_filename"] or "", pick["telegram_file_id"] or "", pick["original_name"] or ""
    pool_rows = conn.execute(
        "SELECT local_filename, telegram_file_id, original_name FROM quest_task_audio WHERE task_id = ? AND (telegram_user_id = '' OR telegram_user_id IS NULL)",
        (task_id,),
    ).fetchall()
    if pool_rows:
        pick = random.choice(pool_rows)
        return pick["local_filename"] or "", pick["telegram_file_id"] or "", pick["original_name"] or ""
    return "", "", ""


def create_daily_quest_for_user(
    conn: sqlite3.Connection,
    user_id: str,
    quest_date: str,
    force_reroll: bool = False,
) -> tuple[Optional[sqlite3.Row], list[sqlite3.Row], bool]:
    existing = conn.execute(
        "SELECT * FROM daily_quests WHERE telegram_user_id = ? AND quest_date = ?",
        (user_id, quest_date),
    ).fetchone()
    if existing and not force_reroll:
        items = conn.execute(
            "SELECT * FROM daily_quest_items WHERE quest_id = ? ORDER BY id ASC",
            (existing["id"],),
        ).fetchall()
        return existing, items, False

    cats = conn.execute(
        """
        SELECT c.id, c.name
        FROM quest_categories c
        WHERE c.active = 1
          AND EXISTS (SELECT 1 FROM quest_tasks t WHERE t.category_id = c.id AND t.active = 1)
          AND NOT EXISTS (
              SELECT 1 FROM user_excluded_quest_categories x
              WHERE x.telegram_user_id = ? AND x.category_id = c.id
          )
        ORDER BY c.id ASC
        """,
        (user_id,),
    ).fetchall()
    if not cats:
        return None, [], False

    if existing and force_reroll:
        conn.execute("DELETE FROM daily_quests WHERE id = ?", (existing["id"],))

    settings = get_settings(conn)
    send_hour = settings.get("quest_send_hour_et", 6)
    tz_row = conn.execute("SELECT timezone FROM users WHERE telegram_user_id = ?", (str(user_id),)).fetchone()
    user_tz = (tz_row["timezone"] if (tz_row and tz_row["timezone"]) else DEFAULT_USER_TIMEZONE)
    window_start, window_end = quest_window_for_date(quest_date, send_hour=send_hour, tz_name=user_tz)

    min_k = min(3, len(cats))
    max_k = min(5, len(cats))
    num_tasks = random.randint(min_k, max_k)
    chosen_cats = random.sample(list(cats), num_tasks)

    now_iso = utc_now_iso()
    cur = conn.execute(
        """
        INSERT INTO daily_quests (telegram_user_id, quest_date, window_start, window_end, bonus_awarded, streak_bonus_awarded, nudge_sent, created_at)
        VALUES (?, ?, ?, ?, 0, 0, 0, ?)
        """,
        (user_id, quest_date, window_start, window_end, now_iso),
    )
    quest_id = cur.lastrowid

    for cat in chosen_cats:
        tasks = conn.execute(
            "SELECT id, title FROM quest_tasks WHERE category_id = ? AND active = 1",
            (cat["id"],),
        ).fetchall()
        if not tasks:
            continue
        chosen_task = random.choice(tasks)
        audio_fn, audio_fid, audio_orig = pick_audio_for_task(conn, chosen_task["id"], user_id)
        conn.execute(
            """
            INSERT INTO daily_quest_items (
                quest_id, category_id, category_name, task_id, task_title, status, audio_filename, audio_file_id, audio_original_name
            )
            VALUES (?, ?, ?, ?, ?, 'pending', ?, ?, ?)
            """,
            (quest_id, cat["id"], cat["name"], chosen_task["id"], chosen_task["title"], audio_fn, audio_fid, audio_orig),
        )

    quest = conn.execute("SELECT * FROM daily_quests WHERE id = ?", (quest_id,)).fetchone()
    items = conn.execute(
        "SELECT * FROM daily_quest_items WHERE quest_id = ? ORDER BY id ASC",
        (quest_id,),
    ).fetchall()
    return quest, items, True


def upsert_user(
    conn: sqlite3.Connection,
    telegram_user_id: str,
    chat_id: str | int,
    display_name: str,
    username: str = "",
) -> sqlite3.Row:
    now = utc_now_iso()
    conn.execute(
        """
        INSERT INTO users (telegram_user_id, chat_id, display_name, username, updated_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(telegram_user_id) DO UPDATE SET
            chat_id = excluded.chat_id,
            display_name = excluded.display_name,
            username = excluded.username,
            updated_at = excluded.updated_at
        """,
        (str(telegram_user_id), str(chat_id), display_name, username, now),
    )
    return conn.execute(
        "SELECT * FROM users WHERE telegram_user_id = ?", (str(telegram_user_id),)
    ).fetchone()


def adjust_user_points(
    conn: sqlite3.Connection, telegram_user_id: str, delta: int, reason: str
) -> int:
    now = utc_now_iso()
    conn.execute(
        "UPDATE users SET points = points + ?, updated_at = ? WHERE telegram_user_id = ?",
        (delta, now, str(telegram_user_id)),
    )
    conn.execute(
        "INSERT INTO point_transactions (telegram_user_id, delta, reason, created_at) VALUES (?, ?, ?, ?)",
        (str(telegram_user_id), delta, reason, now),
    )
    row = conn.execute(
        "SELECT points FROM users WHERE telegram_user_id = ?", (str(telegram_user_id),)
    ).fetchone()
    return int(row["points"]) if row else 0


def normalize_rarity(val: str) -> str:
    cleaned = (val or "basic").strip().lower()
    return cleaned if cleaned in RARITY_ORDER else "basic"


def weighted_pick_rewards(
    candidates: list[sqlite3.Row],
    count: int,
    settings: dict[str, int],
) -> list[int]:
    """Pick up to `count` unique reward IDs weighted by rarity category."""
    tier_weights = {
        "basic": max(1, settings.get("weight_basic", 65)),
        "uncommon": max(1, settings.get("weight_uncommon", 25)),
        "rare": max(1, settings.get("weight_rare", 10)),
    }
    remaining_by_tier: dict[str, list[int]] = {t: [] for t in RARITY_ORDER}
    for row in candidates:
        tier = normalize_rarity(row["rarity"])
        remaining_by_tier[tier].append(int(row["id"]))

    picked: list[int] = []
    for _ in range(min(count, len(candidates))):
        available_tiers = [t for t in RARITY_ORDER if remaining_by_tier[t]]
        if not available_tiers:
            break
        weights = [tier_weights[t] for t in available_tiers]
        chosen_tier = random.choices(available_tiers, weights=weights, k=1)[0]
        chosen_id = random.choice(remaining_by_tier[chosen_tier])
        remaining_by_tier[chosen_tier].remove(chosen_id)
        picked.append(chosen_id)
    return picked


def get_gamble_success_chance(settings: dict[str, int], streak: int) -> int:
    base = settings.get("gamble_base_chance", 70)
    decay = settings.get("gamble_chance_decay", 15)
    floor = settings.get("gamble_min_chance", 10)
    return max(floor, min(100, base - (streak * decay)))




def get_user_reward_pricing(
    conn: sqlite3.Connection, telegram_user_id: str, reward_row: sqlite3.Row
) -> tuple[int, int, int]:
    """Return (current_cost, base_cost, times_redeemed) for a specific user & reward."""
    override = conn.execute(
        "SELECT cost, base_cost, times_redeemed FROM user_reward_prices WHERE telegram_user_id = ? AND reward_id = ?",
        (str(telegram_user_id), int(reward_row["id"])),
    ).fetchone()
    if override:
        return int(override["cost"]), int(override["base_cost"]), int(override["times_redeemed"])
    default_cost = int(reward_row["cost"])
    default_base = int(reward_row["base_cost"]) if "base_cost" in reward_row.keys() else default_cost
    return default_cost, default_base, 0


def find_upgrade_candidate(
    conn: sqlite3.Connection, current_ids: list[int]
) -> Optional[tuple[int, sqlite3.Row, sqlite3.Row]]:
    """Find the lowest-rarity current slot that can upgrade to an unused higher-tier active reward.
    Returns (slot_index, old_reward_row, new_reward_row) or None.
    """
    active_rows = conn.execute("SELECT * FROM rewards WHERE active = 1").fetchall()
    active_by_id = {int(r["id"]): r for r in active_rows}
    current_set = set(current_ids)

    # Check basic slots first, then uncommon slots
    for source_tier_idx in (0, 1):
        source_tier = RARITY_ORDER[source_tier_idx]
        slot_indices = [
            idx
            for idx, rid in enumerate(current_ids)
            if rid in active_by_id and normalize_rarity(active_by_id[rid]["rarity"]) == source_tier
        ]
        if not slot_indices:
            continue
        # Try immediate next tier first, then higher tier if immediate next has no unused rewards
        for target_tier in RARITY_ORDER[source_tier_idx + 1 :]:
            pool = [
                r
                for r in active_rows
                if normalize_rarity(r["rarity"]) == target_tier and int(r["id"]) not in current_set
            ]
            if pool:
                slot_idx = random.choice(slot_indices)
                old_row = active_by_id[current_ids[slot_idx]]
                new_row = random.choice(pool)
                return slot_idx, old_row, new_row
    return None


def roll_reward_choices(
    conn: sqlite3.Connection,
    telegram_user_id: str,
    force_reroll: bool = False,
) -> list[sqlite3.Row]:
    active_rows = conn.execute(
        "SELECT * FROM rewards WHERE active = 1 ORDER BY id ASC"
    ).fetchall()
    if not active_rows:
        conn.execute(
            "UPDATE users SET current_reward_choices = NULL, gamble_success_streak = 0 WHERE telegram_user_id = ?",
            (str(telegram_user_id),),
        )
        return []

    settings = get_settings(conn)
    active_by_id = {int(r["id"]): r for r in active_rows}
    user = conn.execute(
        "SELECT current_reward_choices FROM users WHERE telegram_user_id = ?",
        (str(telegram_user_id),),
    ).fetchone()

    prev_ids: list[int] = []
    if user and user["current_reward_choices"]:
        try:
            parsed = json.loads(user["current_reward_choices"])
            if isinstance(parsed, list):
                prev_ids = [int(i) for i in parsed if int(i) in active_by_id]
        except (ValueError, TypeError):
            prev_ids = []

    target_count = min(3, len(active_rows))

    if not force_reroll and len(prev_ids) == target_count:
        return [active_by_id[i] for i in prev_ids]

    if force_reroll and prev_ids:
        fresh_rows = [r for r in active_rows if int(r["id"]) not in prev_ids]
        if len(fresh_rows) >= target_count:
            chosen_ids = weighted_pick_rewards(fresh_rows, target_count, settings)
        else:
            chosen_ids = [int(r["id"]) for r in fresh_rows]
            remaining_needed = target_count - len(chosen_ids)
            prev_rows = [active_by_id[i] for i in prev_ids]
            chosen_ids += weighted_pick_rewards(prev_rows, remaining_needed, settings)
            random.shuffle(chosen_ids)
    else:
        chosen_ids = weighted_pick_rewards(active_rows, target_count, settings)

    # Fresh roll resets the gamble upgrade streak
    conn.execute(
        "UPDATE users SET current_reward_choices = ?, gamble_success_streak = 0, updated_at = ? WHERE telegram_user_id = ?",
        (json.dumps(chosen_ids), utc_now_iso(), str(telegram_user_id)),
    )
    return [active_by_id[i] for i in chosen_ids]


class TelegramClient:
    def __init__(self, token: str):
        self.token = token
        self.api_base = f"https://api.telegram.org/bot{token}"
        self.file_base = f"https://api.telegram.org/file/bot{token}"

    @property
    def configured(self) -> bool:
        return bool(self.token)

    async def call(
        self,
        method: str,
        data: Optional[dict[str, Any]] = None,
        files: Any = None,
        timeout: float = 35.0,
    ) -> dict[str, Any]:
        if not self.configured:
            raise RuntimeError("TELEGRAM_BOT_TOKEN is not configured.")
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(f"{self.api_base}/{method}", data=data, files=files)
            resp.raise_for_status()
            payload = resp.json()
            if not payload.get("ok"):
                raise RuntimeError(payload.get("description", "Telegram API error"))
            return payload["result"]

    async def download_file(self, file_id: str, dest_dir: Path) -> str:
        file_info = await self.call("getFile", data={"file_id": file_id})
        file_path = file_info["file_path"]
        ext = Path(file_path).suffix.lower() or ".jpg"
        local_name = f"{uuid.uuid4().hex}{ext}"
        dest = dest_dir / local_name
        async with httpx.AsyncClient(timeout=60.0) as client:
            resp = await client.get(f"{self.file_base}/{file_path}")
            resp.raise_for_status()
            dest.write_bytes(resp.content)
        return local_name

    async def send_text(
        self,
        chat_id: str | int,
        text: str,
        reply_markup: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        data: dict[str, Any] = {"chat_id": str(chat_id), "text": text}
        if reply_markup is not None:
            data["reply_markup"] = json.dumps(reply_markup)
        return await self.call("sendMessage", data=data)

    async def edit_message_text(
        self,
        chat_id: str | int,
        message_id: int,
        text: str,
        reply_markup: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        data: dict[str, Any] = {
            "chat_id": str(chat_id),
            "message_id": str(message_id),
            "text": text,
        }
        if reply_markup is not None:
            data["reply_markup"] = json.dumps(reply_markup)
        return await self.call("editMessageText", data=data)

    async def edit_message_caption(
        self,
        chat_id: str | int,
        message_id: int,
        caption: str,
        reply_markup: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        data: dict[str, Any] = {
            "chat_id": str(chat_id),
            "message_id": str(message_id),
            "caption": caption,
        }
        if reply_markup is not None:
            data["reply_markup"] = json.dumps(reply_markup)
        return await self.call("editMessageCaption", data=data)

    async def answer_callback_query(
        self, callback_query_id: str, text: str = "", show_alert: bool = False
    ) -> dict[str, Any]:
        data: dict[str, Any] = {"callback_query_id": callback_query_id}
        if text:
            data["text"] = text
        if show_alert:
            data["show_alert"] = "true"
        return await self.call("answerCallbackQuery", data=data)

    async def send_photo_file(
        self,
        chat_id: str | int,
        file_path: Path,
        caption: str = "",
        reply_markup: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        data: dict[str, Any] = {"chat_id": str(chat_id)}
        if caption:
            data["caption"] = caption
        if reply_markup is not None:
            data["reply_markup"] = json.dumps(reply_markup)
        with file_path.open("rb") as fh:
            return await self.call("sendPhoto", data=data, files={"photo": (file_path.name, fh)})

    async def send_video_id(
        self,
        chat_id: str | int,
        file_id: str,
        caption: str = "",
        reply_markup: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        data: dict[str, Any] = {"chat_id": str(chat_id), "video": file_id}
        if caption:
            data["caption"] = caption
        if reply_markup is not None:
            data["reply_markup"] = json.dumps(reply_markup)
        return await self.call("sendVideo", data=data)

    async def send_video_note_id(
        self,
        chat_id: str | int,
        file_id: str,
        reply_markup: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        data: dict[str, Any] = {"chat_id": str(chat_id), "video_note": file_id}
        if reply_markup is not None:
            data["reply_markup"] = json.dumps(reply_markup)
        return await self.call("sendVideoNote", data=data)

    async def send_audio_file(
        self,
        chat_id: str | int,
        file_path: Path,
        caption: str = "",
        title: str = "",
        filename: str = "",
    ) -> dict[str, Any]:
        data: dict[str, Any] = {"chat_id": str(chat_id)}
        if caption:
            data["caption"] = caption
        if title:
            data["title"] = title
        upload_name = filename or file_path.name
        with file_path.open("rb") as fh:
            return await self.call("sendAudio", data=data, files={"audio": (upload_name, fh)})

    async def send_audio_id(
        self,
        chat_id: str | int,
        file_id: str,
        caption: str = "",
        title: str = "",
    ) -> dict[str, Any]:
        data: dict[str, Any] = {"chat_id": str(chat_id), "audio": file_id}
        if caption:
            data["caption"] = caption
        if title:
            data["title"] = title
        return await self.call("sendAudio", data=data)

    async def send_media_group_files(
        self, chat_id: str | int, file_paths: list[Path], caption: str = ""
    ) -> list[dict[str, Any]]:
        media = []
        opened = []
        files = {}
        try:
            for idx, path in enumerate(file_paths):
                attach_name = f"photo_{idx}"
                item: dict[str, Any] = {"type": "photo", "media": f"attach://{attach_name}"}
                if idx == 0 and caption:
                    item["caption"] = caption
                media.append(item)
                fh = path.open("rb")
                opened.append(fh)
                files[attach_name] = (path.name, fh)
            return await self.call(
                "sendMediaGroup",
                data={"chat_id": str(chat_id), "media": json.dumps(media)},
                files=files,
            )
        finally:
            for fh in opened:
                fh.close()


tg_client = TelegramClient(TELEGRAM_BOT_TOKEN)


class IglooHomeClient:
    TOKEN_URL = "https://auth.igloohome.co/oauth2/token"
    API_BASE = "https://api.igloohome.co/home"

    def __init__(self, client_id: str, client_secret: str) -> None:
        self.client_id = client_id
        self.client_secret = client_secret
        self._access_token: Optional[str] = None
        self._token_expires_at: float = 0.0

    @property
    def configured(self) -> bool:
        return bool(self.client_id and self.client_secret)

    async def _get_token(self) -> str:
        if not self.configured:
            raise RuntimeError("igloohome CLIENT_ID / CLIENT_SECRET not configured")
        if self._access_token and time.time() < self._token_expires_at:
            return self._access_token
        creds = base64.b64encode(f"{self.client_id}:{self.client_secret}".encode("utf-8")).decode("ascii")
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(
                self.TOKEN_URL,
                headers={
                    "Authorization": f"Basic {creds}",
                    "Content-Type": "application/x-www-form-urlencoded",
                },
                data={"grant_type": "client_credentials"},
            )
            if resp.status_code >= 400:
                raise RuntimeError(f"igloohome token HTTP {resp.status_code}: {resp.text[:300]}")
            payload = resp.json()
        token = payload.get("access_token")
        if not token:
            raise RuntimeError(f"igloohome token error: {payload}")
        expires_in = int(payload.get("expires_in", 86400))
        self._access_token = token
        self._token_expires_at = time.time() + max(60, expires_in - 300)
        return token

    def _next_variance(self, device_id: str, max_variance: int = 3) -> int:
        key = f"igloo_var:{device_id}"
        with get_db() as conn:
            row = conn.execute("SELECT value FROM bot_state WHERE key = ?", (key,)).fetchone()
            cur = int(row["value"]) if row else 0
            nxt = (cur % max_variance) + 1
            conn.execute(
                "INSERT INTO bot_state(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, str(nxt)),
            )
            return nxt

    async def create_onetime_pin(
        self,
        device_id: str,
        access_name: str = "Telegram User",
        now_et: Optional[datetime] = None,
        tz_name: Optional[str] = None,
    ) -> dict[str, str]:
        """Generate an immediate-use Hourly AlgoPIN starting at the top of the current hour in the lock/user's timezone."""
        token = await self._get_token()
        cur = now_for_user(tz_name, now_et) if tz_name else (now_et or now_eastern())
        start_dt = cur.replace(minute=0, second=0, microsecond=0)
        # If >= 45 min past the hour, give a 2-hour window so the user always has at least 15-75 min
        duration_hours = 2 if cur.minute >= 45 else 1
        end_dt = start_dt + timedelta(hours=duration_hours)
        variance = self._next_variance(device_id, max_variance=3)
        safe_name = re.sub(r"[^A-Za-z0-9 _-]", "", (access_name or "")).strip()[:30] or "Telegram User"

        url = f"{self.API_BASE}/devices/{device_id}/algopin/hourly"
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        start_str = start_dt.isoformat(timespec="seconds")
        end_str = end_dt.isoformat(timespec="seconds")
        tz_abbr = end_dt.tzname() or "ET"
        expires_label = end_dt.strftime(f"%I:%M %p {tz_abbr}").lstrip("0")

        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(
                url,
                headers=headers,
                json={
                    "variance": variance,
                    "startDate": start_str,
                    "endDate": end_str,
                    "accessName": safe_name,
                },
            )
            if resp.status_code >= 400:
                raise RuntimeError(
                    f"igloohome HTTP {resp.status_code} ({start_str} -> {end_str}): {resp.text[:300]}"
                )
            data = resp.json()
            pin = data.get("pin")
            if not pin:
                raise RuntimeError(f"igloohome did not return a PIN: {data}")
            return {
                "pin": str(pin),
                "pin_id": str(data.get("pinId", "")),
                "start_date": start_str,
                "end_date": end_str,
                "expires_label": expires_label,
            }


igloo_client = IglooHomeClient(IGLOO_CLIENT_ID, IGLOO_CLIENT_SECRET)
_user_igloo_clients: dict[tuple[str, str], IglooHomeClient] = {}


def get_igloo_client_for_user(
    conn: sqlite3.Connection, user_id: str
) -> IglooHomeClient:
    row = conn.execute(
        "SELECT lockbox_client_id, lockbox_client_secret FROM users WHERE telegram_user_id = ?",
        (user_id,),
    ).fetchone()
    if row:
        cid = (row["lockbox_client_id"] or "").strip()
        csec = (row["lockbox_client_secret"] or "").strip()
        if cid and csec:
            key = (cid, csec)
            cli = _user_igloo_clients.get(key)
            if cli is None:
                cli = IglooHomeClient(cid, csec)
                _user_igloo_clients[key] = cli
            return cli
    return igloo_client


def is_lockbox_approval_hours(now_et: Optional[datetime] = None) -> bool:
    cur = now_et or now_eastern()
    return 9 <= cur.hour < 22


async def review_lockbox_request(
    req_id: int,
    approve: bool,
    client: TelegramClient,
    igloo: Optional[IglooHomeClient] = None,
    reviewer_name: str = "Admin",
) -> dict[str, Any]:
    with get_db() as conn:
        req = conn.execute("SELECT * FROM lockbox_requests WHERE id = ?", (req_id,)).fetchone()
        if not req:
            raise HTTPException(status_code=404, detail="Lockbox request not found")
        if req["status"] != "pending":
            return {
                "id": req_id,
                "status": req["status"],
                "already_reviewed": True,
                "pin_code": req["pin_code"],
            }
        uid = str(req["telegram_user_id"])
        device_id = req["device_id"]
        user = conn.execute(
            "SELECT chat_id, display_name, timezone FROM users WHERE telegram_user_id = ?", (uid,)
        ).fetchone()
        user_chat_id = user["chat_id"] if user else uid
        user_name = user["display_name"] if user else uid
        user_tz = (user["timezone"] if (user and "timezone" in user.keys() and user["timezone"]) else DEFAULT_USER_TIMEZONE)
        igloo_cli = igloo or get_igloo_client_for_user(conn, uid)

    now = utc_now_iso()
    if approve:
        if not igloo_cli.configured:
            raise HTTPException(status_code=500, detail="igloohome CLIENT_ID / CLIENT_SECRET not configured.")
        try:
            pin_info = await igloo_cli.create_onetime_pin(device_id, access_name=f"TG: {user_name}", tz_name=user_tz)
        except Exception as exc:
            logger.error("igloohome PIN generation failed for req %s: %s", req_id, exc)
            raise HTTPException(status_code=502, detail=f"igloohome API error: {exc}")
        pin_code = pin_info["pin"]
        with get_db() as conn:
            conn.execute(
                "UPDATE lockbox_requests SET status = 'approved', pin_code = ?, resolved_at = ? WHERE id = ?",
                (pin_code, now, req_id),
            )
            menu_markup = build_main_menu_markup(conn, uid)
        exp_note = f"Active now — valid until {pin_info['expires_label']}." if pin_info.get("expires_label") else "Active now." ; user_msg = f"🔑 Your lockbox request was approved!\n\nAccess Code: {pin_code}\n({exp_note})"
        result = {
            "id": req_id,
            "status": "approved",
            "already_reviewed": False,
            "pin_code": pin_code,
            "user_name": user_name,
        }
    else:
        with get_db() as conn:
            conn.execute(
                "UPDATE lockbox_requests SET status = 'denied', resolved_at = ? WHERE id = ?",
                (now, req_id),
            )
            menu_markup = build_main_menu_markup(conn, uid)
        user_msg = "Your lockbox key request was denied this time."
        result = {
            "id": req_id,
            "status": "denied",
            "already_reviewed": False,
            "pin_code": "",
            "user_name": user_name,
        }

    if client.configured and user_chat_id:
        try:
            await client.send_text(user_chat_id, user_msg, reply_markup=menu_markup)
        except Exception as exc:
            logger.error("Failed notifying user %s about lockbox review: %s", uid, exc)

    lb_sync_line = (
        f"🔑 Approved by {reviewer_name} — Code sent: {result['pin_code']}"
        if approve
        else f"❌ Denied by {reviewer_name}"
    )
    await sync_admin_review_messages(client, "lockbox_request", req_id, lb_sync_line)

    return result


def build_verify_submenu_markup(
    conn: Optional[sqlite3.Connection] = None, user_id: Optional[str] = None
) -> dict[str, Any]:
    rows: list[list[dict[str, str]]] = []
    items: list[sqlite3.Row] = []
    if user_id:
        if conn is not None:
            _, items = get_active_quest_items(conn, user_id)
        else:
            with get_db() as tmp_conn:
                _, items = get_active_quest_items(tmp_conn, user_id)
        for item in items:
            if item["status"] == "approved":
                continue
            prefix = "✨ " if item["is_bonus"] else ("📌 " if item["is_custom"] else "")
            suffix = " (⏳ Pending)" if item["status"] == "submitted" else ""
            row_btns = [
                {
                    "text": f"{prefix}Verify {item['category_name']}{suffix}",
                    "callback_data": f"action:verify_task:{item['id']}",
                }
            ]
            if (("audio_file_id" in item.keys() and (item["audio_file_id"] or "").strip()) or ("audio_filename" in item.keys() and (item["audio_filename"] or "").strip())):
                row_btns.append(
                    {
                        "text": "🎧 Audio",
                        "callback_data": f"action:play_audio:{item['id']}",
                    }
                )
            rows.append(row_btns)
        regular_items = [it for it in items if not it["is_bonus"] and not it["is_custom"]]
        if regular_items and all(it["status"] == "approved" for it in regular_items):
            rows.append([{"text": "✨ Get a Bonus Task", "callback_data": "action:claim_bonus_task"}])
    rows.append([{"text": "Upload verification picture", "callback_data": "action:upload_verification"}])
    rows.append([{"text": "← Back to Main Menu", "callback_data": "action:menu_main"}])
    return {"inline_keyboard": rows}


def parse_env_admin_ids() -> list[str]:
    return [x.strip() for x in (ADMIN_CHAT_ID or "").split(",") if x.strip()]


def get_admin_chat_ids(
    conn: Optional[sqlite3.Connection] = None,
    exclude_chat_id: Optional[str | int] = None,
) -> list[str]:
    ids: list[str] = []
    seen: set[str] = set()
    excl = str(exclude_chat_id).strip() if exclude_chat_id is not None else ""

    for aid in parse_env_admin_ids():
        if aid and aid != excl and aid not in seen:
            seen.add(aid)
            ids.append(aid)

    def _fetch_db_admins(c: sqlite3.Connection) -> list[str]:
        rows = c.execute(
            "SELECT chat_id, telegram_user_id FROM users WHERE is_admin = 1"
        ).fetchall()
        out = []
        for r in rows:
            cid = str(r["chat_id"] or r["telegram_user_id"] or "").strip()
            if cid:
                out.append(cid)
        return out

    db_admins = _fetch_db_admins(conn) if conn is not None else []
    if conn is None:
        with get_db() as tmp_conn:
            db_admins = _fetch_db_admins(tmp_conn)
    for cid in db_admins:
        if cid and cid != excl and cid not in seen:
            seen.add(cid)
            ids.append(cid)
    return ids


def is_admin_actor(
    chat_id: str | int,
    user_id: str | int,
    conn: Optional[sqlite3.Connection] = None,
) -> bool:
    env_ids = parse_env_admin_ids()
    s_chat = str(chat_id).strip()
    s_user = str(user_id).strip()
    if s_chat in env_ids or s_user in env_ids:
        return True

    def _check_db(c: sqlite3.Connection) -> tuple[bool, bool]:
        has_any_db_admin = bool(
            c.execute("SELECT 1 FROM users WHERE is_admin = 1 LIMIT 1").fetchone()
        )
        matched = bool(
            c.execute(
                "SELECT 1 FROM users WHERE is_admin = 1 AND (telegram_user_id = ? OR chat_id = ?) LIMIT 1",
                (s_user, s_chat),
            ).fetchone()
        )
        return has_any_db_admin, matched

    if conn is not None:
        has_db_admin, matched = _check_db(conn)
    else:
        with get_db() as tmp_conn:
            has_db_admin, matched = _check_db(tmp_conn)
    if matched:
        return True
    return not env_ids and not has_db_admin


def record_admin_review_message(
    entity_type: str,
    entity_id: int,
    admin_chat_id: str | int,
    message_id: Optional[int],
    base_text: str,
    is_caption: bool = False,
) -> None:
    if not message_id:
        return
    try:
        with get_db() as conn:
            conn.execute(
                """
                INSERT INTO admin_review_messages (entity_type, entity_id, admin_chat_id, message_id, is_caption, base_text)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (entity_type, int(entity_id), str(admin_chat_id), int(message_id), 1 if is_caption else 0, base_text),
            )
    except Exception as exc:
        logger.warning("Failed recording admin review message: %s", exc)


async def sync_admin_review_messages(
    client: TelegramClient,
    entity_type: str,
    entity_id: int,
    status_line: str,
) -> None:
    if not client or not client.configured:
        return
    with get_db() as conn:
        rows = conn.execute(
            """
            SELECT id, admin_chat_id, message_id, is_caption, base_text
            FROM admin_review_messages
            WHERE entity_type = ? AND entity_id = ?
            """,
            (entity_type, int(entity_id)),
        ).fetchall()
    if not rows:
        return
    empty_markup = {"inline_keyboard": []}
    for r in rows:
        updated_text = f"{r['base_text']}\n\n{status_line}".strip()
        try:
            if r["is_caption"]:
                if hasattr(client, "edit_message_caption"):
                    await client.edit_message_caption(r["admin_chat_id"], int(r["message_id"]), updated_text[:1024], reply_markup=empty_markup)
            else:
                if hasattr(client, "edit_message_text"):
                    await client.edit_message_text(r["admin_chat_id"], int(r["message_id"]), updated_text[:4096], reply_markup=empty_markup)
        except Exception as exc:
            logger.warning("Failed syncing admin review message %s/%s: %s", r["admin_chat_id"], r["message_id"], exc)


def is_clothing_upload_enabled(
    conn: Optional[sqlite3.Connection], user_id: Optional[str]
) -> bool:
    if not user_id:
        return False

    def _check(c: sqlite3.Connection) -> bool:
        row = c.execute(
            "SELECT clothing_upload_enabled FROM users WHERE telegram_user_id = ?",
            (str(user_id),),
        ).fetchone()
        return bool(row and "clothing_upload_enabled" in row.keys() and row["clothing_upload_enabled"])

    if conn is not None:
        return _check(conn)
    with get_db() as tmp_conn:
        return _check(tmp_conn)


async def notify_admins_text(
    client: TelegramClient,
    text: str,
    reply_markup: Optional[dict[str, Any]] = None,
    exclude_chat_id: Optional[str | int] = None,
    log_label: str = "admin notification",
) -> None:
    for aid in get_admin_chat_ids(exclude_chat_id=exclude_chat_id):
        try:
            await client.send_text(aid, text, reply_markup=reply_markup)
        except Exception as exc:
            logger.error("Failed sending %s to admin %s: %s", log_label, aid, exc)


def get_user_points_label(
    conn: Optional[sqlite3.Connection] = None,
    user_id: Optional[str] = None,
    raw_label: Optional[str] = None,
) -> str:
    if raw_label is not None:
        cleaned = str(raw_label).strip()
        return cleaned or "Points"
    if not user_id:
        return "Points"

    def _fetch(c: sqlite3.Connection) -> str:
        row = c.execute(
            "SELECT points_label FROM users WHERE telegram_user_id = ?",
            (str(user_id),),
        ).fetchone()
        val = (row["points_label"] or "").strip() if (row and "points_label" in row.keys()) else ""
        return val or "Points"

    if conn is not None:
        return _fetch(conn)
    with get_db() as tmp_conn:
        return _fetch(tmp_conn)


def format_points_amount(amount: int, points_label: str = "Points") -> str:
    lbl = (points_label or "").strip() or "Points"
    if lbl.lower() == "points":
        return f"{amount} pt{'s' if abs(amount) != 1 else ''}"
    if abs(amount) == 1 and len(lbl) > 2 and lbl.lower().endswith("s") and not lbl.lower().endswith("ss"):
        return f"{amount} {lbl[:-1]}"
    return f"{amount} {lbl}"


def format_points_signed(delta: int, points_label: str = "Points") -> str:
    sign = "+" if delta >= 0 else "-"
    return f"{sign}{format_points_amount(abs(delta), points_label)}"


async def grant_points_with_notification(
    target_user_id: str,
    delta: int,
    reason: str,
    client: Optional[TelegramClient] = None,
) -> dict[str, Any]:
    clean_reason = (reason or "").strip() or "Bonus from admin"
    with get_db() as conn:
        user = conn.execute(
            "SELECT telegram_user_id, chat_id, display_name, username, points_label FROM users WHERE telegram_user_id = ?",
            (str(target_user_id),),
        ).fetchone()
        if not user:
            raise HTTPException(status_code=404, detail="User not found")
        new_balance = adjust_user_points(conn, str(target_user_id), int(delta), clean_reason)
        pts_label = get_user_points_label(raw_label=user["points_label"] if "points_label" in user.keys() else "")
        target_chat_id = str(user["chat_id"] or "")
        display_name = user["display_name"] or str(target_user_id)
        menu_markup = build_main_menu_markup(conn, str(target_user_id))

    if client and client.configured and target_chat_id:
        if delta >= 0:
            header = f"🎁 You received {format_points_signed(delta, pts_label)}!"
        else:
            header = f"📉 {format_points_amount(abs(delta), pts_label)} were deducted."
        user_msg = (
            f"{header}\n"
            f"Reason: {clean_reason}\n"
            f"New Balance: {format_points_amount(new_balance, pts_label)}"
        )
        try:
            await client.send_text(target_chat_id, user_msg, reply_markup=menu_markup)
        except Exception as exc:
            logger.error("Failed notifying user %s about point grant: %s", target_user_id, exc)

    return {
        "telegram_user_id": str(target_user_id),
        "display_name": display_name,
        "delta": int(delta),
        "reason": clean_reason,
        "points": new_balance,
        "points_label": pts_label,
    }


def has_pending_clothing_selection(
    conn: Optional[sqlite3.Connection], user_id: Optional[str]
) -> bool:
    if not user_id:
        return False

    def _check(c: sqlite3.Connection) -> bool:
        row = c.execute(
            "SELECT pending_clothing_selection_at FROM users WHERE telegram_user_id = ?",
            (user_id,),
        ).fetchone()
        return bool(row and (row["pending_clothing_selection_at"] or "").strip())

    if conn is not None:
        return _check(conn)
    with get_db() as tmp_conn:
        return _check(tmp_conn)


def build_clothing_submenu_markup(
    conn: Optional[sqlite3.Connection] = None, user_id: Optional[str] = None
) -> dict[str, Any]:
    rows: list[list[dict[str, str]]] = []
    if has_pending_clothing_selection(conn, user_id):
        rows.append([{"text": "📸 Verify Clothing Selection", "callback_data": "action:upload_clothing_selection_verify"}])
    rows.append([{"text": "📷 Upload clothing", "callback_data": "action:upload_clothing"}])
    rows.append([{"text": "← Back to Main Menu", "callback_data": "action:menu_main"}])
    return {"inline_keyboard": rows}


def format_tasks_submenu_text(items: list[sqlite3.Row]) -> str:
    if not items:
        return (
            "📋 Tasks\n\n"
            "No daily tasks assigned right now.\n"
            "Tap Upload verification picture below to submit a general verification photo:"
        )
    lines = ["📋 Today's Tasks", ""]
    for it in items:
        if it["status"] == "approved":
            icon = "✅"
            status_note = f" (+{it['points_awarded']} pts)" if it["points_awarded"] else " (Done)"
        elif it["status"] == "submitted":
            icon = "⏳"
            status_note = " (Waiting for approval)"
        else:
            icon = "⬜"
            status_note = ""
        tag = " [Bonus]" if it["is_bonus"] else (" [Custom]" if it["is_custom"] else "")
        lines.append(f"{icon} [{it['category_name']}]{tag} {it['task_title']}{status_note}")
    remaining = [it for it in items if it["status"] != "approved"]
    regular_items = [it for it in items if not it["is_bonus"] and not it["is_custom"]]
    all_regular_done = bool(regular_items) and all(it["status"] == "approved" for it in regular_items)
    lines.append("")
    if all_regular_done and not remaining:
        lines.append("🎉 All of today's tasks are complete! Tap ✨ Get a Bonus Task below if you'd like an extra task.")
    elif remaining:
        lines.append("Tap an unfinished task below to submit your verification photo:")
    return "\n".join(lines)


def build_main_menu_markup(
    conn: Optional[sqlite3.Connection] = None, user_id: Optional[str] = None
) -> dict[str, Any]:
    remaining_count = 0
    if user_id:
        if conn is not None:
            _, items = get_active_quest_items(conn, user_id)
        else:
            with get_db() as tmp_conn:
                _, items = get_active_quest_items(tmp_conn, user_id)
        remaining_count = sum(1 for it in items if it["status"] != "approved")
    tasks_label = (
        f"📋 Tasks ({remaining_count} left)"
        if remaining_count > 0
        else "📋 Tasks"
    )
    rows: list[list[dict[str, str]]] = []
    if has_pending_clothing_selection(conn, user_id):
        rows.append([{"text": "📸 Verify Clothing Selection", "callback_data": "action:upload_clothing_selection_verify"}])
    pts_label = get_user_points_label(conn, user_id) if user_id else "Points"
    rows.append([{"text": tasks_label, "callback_data": "action:menu_tasks"}])
    if is_clothing_upload_enabled(conn, user_id):
        rows.append([{"text": "👗 Clothing Wardrobe", "callback_data": "action:menu_clothing"}])
    rows.extend(
        [
            [{"text": "Select a Reward (3 Random Choices)", "callback_data": "action:rewards"}],
            [{"text": f"{pts_label} History", "callback_data": "action:history"}],
        ]
    )
    if user_id:
        is_explicit_admin = str(user_id) in parse_env_admin_ids()
        if not is_explicit_admin:
            def _is_db_admin(c: sqlite3.Connection) -> bool:
                r = c.execute("SELECT is_admin, chat_id FROM users WHERE telegram_user_id = ?", (user_id,)).fetchone()
                if not r:
                    return False
                return bool(r["is_admin"]) or str(r["chat_id"] or "") in parse_env_admin_ids()
            is_explicit_admin = _is_db_admin(conn) if conn is not None else False
            if conn is None:
                with get_db() as tmp_conn:
                    is_explicit_admin = _is_db_admin(tmp_conn)
        if is_explicit_admin:
            rows.append([{"text": "🎁 Give Points (Admin)", "callback_data": "action:admin_give_points"}])
    if user_id:
        def _has_lockbox(c: sqlite3.Connection) -> bool:
            u_row = c.execute(
                "SELECT lockbox_device_id FROM users WHERE telegram_user_id = ?", (user_id,)
            ).fetchone()
            return bool(u_row and (u_row["lockbox_device_id"] or "").strip())
        has_lb = _has_lockbox(conn) if conn is not None else False
        if conn is None:
            with get_db() as tmp_conn:
                has_lb = _has_lockbox(tmp_conn)
        if has_lb:
            rows.append([{"text": "🔑 Request Lockbox Key", "callback_data": "action:request_lockbox"}])
    return {"inline_keyboard": rows}


def build_clothing_verify_markup(sub_id: int, pts: int) -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [
                {"text": f"Approve (+{pts} pt{'s' if pts != 1 else ''})", "callback_data": f"approve_sub:{sub_id}:{pts}"},
                {"text": "Reject", "callback_data": f"reject_sub:{sub_id}"},
            ]
        ]
    }


def build_rewards_message(
    points: int,
    choices: list[sqlite3.Row],
    settings: dict[str, int],
    gamble_streak: int = 0,
    can_upgrade: bool = True,
    user_costs: Optional[dict[int, int]] = None,
    points_label: str = "Points",
) -> tuple[str, dict[str, Any]]:
    lbl = (points_label or "").strip() or "Points"
    if not choices:
        return (
            f"Your balance: {format_points_amount(points, lbl)}.\n\nNo active rewards are configured yet. Ask the admin to add rewards in the web dashboard.",
            {"inline_keyboard": [[{"text": "Back to Menu", "callback_data": "action:menu"}]]},
        )

    reroll_cost = settings.get("reroll_cost", 2)
    gamble_cost = settings.get("gamble_cost", 5)
    win_chance = get_gamble_success_chance(settings, gamble_streak)
    fail_chance = 100 - win_chance

    lines = [
        f"Your {lbl}: {format_points_amount(points, lbl)}",
        "",
        "Your 3 current reward choices (stay until you pick one, upgrade, or re-roll):",
    ]
    keyboard = []
    for idx, r in enumerate(choices, start=1):
        r_label = RARITY_LABELS.get(normalize_rarity(r["rarity"]), "Basic")
        r_cost = user_costs[int(r["id"])] if (user_costs and int(r["id"]) in user_costs) else int(r["cost"])
        desc = f" — {r['description']}" if r["description"] else ""
        lines.append(f"{idx}. [{r_label}] {r['title']} ({format_points_amount(r_cost, lbl)}){desc}")
        keyboard.append(
            [
                {
                    "text": f"[{r_label}] {r['title']} ({format_points_amount(r_cost, lbl)})",
                    "callback_data": f"redeem:{r['id']}",
                }
            ]
        )

    if can_upgrade:
        lines.append("")
        lines.append(
            f"Gamble Upgrade Odds: {win_chance}% upgrade / {fail_chance}% fail "
            f"(Cost: {format_points_amount(gamble_cost, lbl)} • Successful upgrades this roll: {gamble_streak})"
        )
        gamble_label = (
            f"Gamble Upgrade ({format_points_amount(gamble_cost, lbl)} • {win_chance}% chance)"
            if gamble_cost > 0
            else f"Gamble Upgrade (Free • {win_chance}% chance)"
        )
        keyboard.append([{"text": gamble_label, "callback_data": "action:gamble"}])
    else:
        lines.append("")
        lines.append("All current choices are already at the highest available rarity!")

    reroll_label = (
        f"Re-roll 3 New Choices ({format_points_amount(reroll_cost, lbl)})"
        if reroll_cost > 0
        else "Re-roll 3 New Choices (Free)"
    )
    keyboard.append([{"text": reroll_label, "callback_data": "action:reroll"}])
    keyboard.append([{"text": "Back to Menu", "callback_data": "action:menu"}])
    return "\n".join(lines), {"inline_keyboard": keyboard}


def sender_display_info(sender: dict[str, Any]) -> tuple[str, str, str]:
    user_id = str(sender.get("id", ""))
    first_name = sender.get("first_name", "")
    last_name = sender.get("last_name", "")
    full_name = f"{first_name} {last_name}".strip() or sender.get("username") or "Telegram User"
    username = sender.get("username") or ""
    return user_id, full_name, username


async def send_points_menu(
    client: TelegramClient, chat_id: str | int, user_id: str
) -> None:
    with get_db() as conn:
        user = conn.execute(
            "SELECT points, quest_streak, points_label, streak_freezes FROM users WHERE telegram_user_id = ?", (user_id,)
        ).fetchone()
        settings = get_settings(conn)
        markup = build_main_menu_markup(conn, user_id)
    points = int(user["points"]) if user else 0
    streak = int(user["quest_streak"]) if user else 0
    freezes = int(user["streak_freezes"]) if (user and "streak_freezes" in user.keys() and user["streak_freezes"]) else 0
    pts_label = get_user_points_label(raw_label=user["points_label"] if (user and "points_label" in user.keys()) else "")
    streak_line = f"Current Streak: 🔥 {streak} day{'s' if streak != 1 else ''}\n" if streak > 0 else ""
    if freezes > 0:
        streak_line += f"Streak Freezes: 🧊 {freezes}\n"
    v_pts = settings.get("verification_points", 1)
    comp_bonus = settings.get("quest_completion_bonus", 5)
    text = (
        f"{pts_label} & Rewards Menu\n"
        f"Current Balance: {format_points_amount(points, pts_label)}\n"
        f"{streak_line}\n"
        f"• Upload clothing: adds directly to your album\n"
        f"• Upload verification picture: {format_points_signed(v_pts, pts_label)} when approved\n"
        f"• Quest tasks: +1 to +{format_points_amount(3, pts_label)} when approved (+{format_points_amount(comp_bonus, pts_label)} bonus for finishing all today's tasks)\n\n"
        f"Choose an option below:"
    )
    await client.send_text(chat_id, text, reply_markup=markup)




def build_approval_markup(sub_id: int) -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [
                {"text": "Approve +1", "callback_data": f"approve_sub:{sub_id}:1"},
                {"text": "Approve +2", "callback_data": f"approve_sub:{sub_id}:2"},
                {"text": "Approve +3", "callback_data": f"approve_sub:{sub_id}:3"},
            ],
            [
                {"text": "Reject", "callback_data": f"reject_sub:{sub_id}"},
            ],
        ]
    }


async def review_submission(
    submission_id: int,
    approve: bool,
    client: TelegramClient,
    points_override: Optional[int] = None,
    rejection_reason: str = "",
    reviewer_name: str = "Admin",
) -> dict[str, Any]:
    with get_db() as conn:
        sub = conn.execute(
            "SELECT * FROM submissions WHERE id = ?", (submission_id,)
        ).fetchone()
        if not sub:
            raise HTTPException(status_code=404, detail="Submission not found")
        if sub["status"] != "pending":
            return {
                "id": submission_id,
                "status": sub["status"],
                "already_reviewed": True,
                "points_awarded": int(sub["points_awarded"]),
            }

        uid = str(sub["telegram_user_id"])
        sub_type = sub["submission_type"]
        quest_item_id = sub["quest_item_id"]
        cat_name = sub["category_name"] or ""
        task_title = sub["task_title"] or ""
        pts = int(points_override) if points_override is not None else int(sub["pending_points"])
        user = conn.execute(
            "SELECT chat_id, display_name, points, quest_streak, best_quest_streak, last_completed_quest_date, points_label, streak_freezes FROM users WHERE telegram_user_id = ?",
            (uid,),
        ).fetchone()
        user_chat_id = user["chat_id"] if user else uid
        user_name = user["display_name"] if user else uid
        user_pts_label = get_user_points_label(raw_label=user["points_label"] if (user and "points_label" in user.keys()) else "")
        settings = get_settings(conn)
        bonus_awarded_now = 0
        streak_bonus_now = 0
        new_streak = int(user["quest_streak"]) if user else 0
        admin_bonus_note = ""

        if approve:
            reason_label = (
                f"Approved {cat_name} task"
                if sub_type == "quest_task" and cat_name
                else ("Approved clothing selection verification" if sub_type == "clothing_selection" else f"Approved {sub_type} picture")
            )
            new_balance = adjust_user_points(conn, uid, pts, reason_label)
            conn.execute(
                "UPDATE submissions SET status = 'approved', points_awarded = ? WHERE id = ?",
                (pts, submission_id),
            )
            praise_prefix = ""
            if sub_type in ("verification", "quest_task", "clothing_selection"):
                praise_rows = conn.execute("SELECT phrase FROM praise_phrases").fetchall()
                if praise_rows:
                    praise_prefix = f"{random.choice(praise_rows)['phrase']}\n\n"

            bonus_lines = []
            if sub_type == "quest_task" and quest_item_id:
                now_iso = utc_now_iso()
                conn.execute(
                    """
                    UPDATE daily_quest_items
                    SET status = 'approved', approved_at = ?, points_awarded = ?
                    WHERE id = ?
                    """,
                    (now_iso, pts, quest_item_id),
                )
                qi_row = conn.execute(
                    "SELECT quest_id FROM daily_quest_items WHERE id = ?", (quest_item_id,)
                ).fetchone()
                if qi_row:
                    quest = conn.execute(
                        "SELECT * FROM daily_quests WHERE id = ?", (qi_row["quest_id"],)
                    ).fetchone()
                    if quest and not quest["bonus_awarded"]:
                        all_items = conn.execute(
                            "SELECT status, submitted_at FROM daily_quest_items WHERE quest_id = ? AND is_bonus = 0 AND is_custom = 0",
                            (quest["id"],),
                        ).fetchall()
                        if all_items and all(
                            it["status"] == "approved"
                            and it["submitted_at"]
                            and it["submitted_at"] <= quest["window_end"]
                            for it in all_items
                        ):
                            comp_bonus = settings.get("quest_completion_bonus", 5)
                            if comp_bonus > 0:
                                new_balance = adjust_user_points(
                                    conn, uid, comp_bonus, f"Completed all quest tasks ({quest['quest_date']})"
                                )
                                bonus_awarded_now = comp_bonus

                            q_date = datetime.strptime(quest["quest_date"], "%Y-%m-%d").date()
                            prev_date_str = (q_date - timedelta(days=1)).strftime("%Y-%m-%d")
                            last_done = user["last_completed_quest_date"] if user else None
                            cur_streak = int(user["quest_streak"]) if user else 0
                            best_streak = int(user["best_quest_streak"]) if user else 0
                            cur_freezes = int(user["streak_freezes"]) if (user and "streak_freezes" in user.keys() and user["streak_freezes"]) else 0
                            freezes_used_now = 0
                            if last_done == prev_date_str:
                                new_streak = cur_streak + 1
                            elif last_done == quest["quest_date"]:
                                new_streak = max(cur_streak, 1)
                            elif last_done and cur_streak > 0:
                                try:
                                    last_done_date = datetime.strptime(last_done, "%Y-%m-%d").date()
                                    missed_days = (q_date - last_done_date).days - 1
                                except ValueError:
                                    missed_days = 0
                                if missed_days > 0 and cur_freezes >= missed_days:
                                    freezes_used_now = missed_days
                                    cur_freezes -= missed_days
                                    new_streak = cur_streak + 1
                                else:
                                    new_streak = 1
                            else:
                                new_streak = 1
                            best_streak = max(best_streak, new_streak)
                            conn.execute(
                                """
                                UPDATE users
                                SET quest_streak = ?, best_quest_streak = ?, last_completed_quest_date = ?, streak_freezes = ?, updated_at = ?
                                WHERE telegram_user_id = ?
                                """,
                                (new_streak, best_streak, quest["quest_date"], cur_freezes, now_iso, uid),
                            )
                            if freezes_used_now > 0:
                                bonus_lines.append(
                                    f"🧊 Streak Freeze used ({freezes_used_now}x)! Your 🔥 {new_streak}-day streak was saved! ({cur_freezes} freeze{'s' if cur_freezes != 1 else ''} left)"
                                )

                            s3 = settings.get("streak_3_bonus", 5)
                            s7 = settings.get("streak_7_bonus", 10)
                            if new_streak == 3 and s3 > 0:
                                streak_bonus_now = s3
                            elif new_streak > 0 and new_streak % 7 == 0 and s7 > 0:
                                streak_bonus_now = s7
                            if streak_bonus_now > 0:
                                new_balance = adjust_user_points(
                                    conn, uid, streak_bonus_now, f"{new_streak}-day quest streak milestone!"
                                )

                            conn.execute(
                                "UPDATE daily_quests SET bonus_awarded = 1, streak_bonus_awarded = ? WHERE id = ?",
                                (streak_bonus_now, quest["id"]),
                            )
                            bonus_lines.append(
                                f"🎉 All tasks completed! You earned +{bonus_awarded_now} bonus pts! 🔥 {new_streak}-day streak!"
                            )
                            if streak_bonus_now > 0:
                                bonus_lines.append(
                                    f"🏆 {new_streak}-day streak milestone bonus: +{streak_bonus_now} extra pts!"
                                )
                            admin_bonus_note = (
                                f"🎉 {user_name} completed all tasks for {quest['quest_date']} "
                                f"(+{bonus_awarded_now} bonus pts, 🔥 {new_streak}-day streak"
                                + (f", +{streak_bonus_now} streak milestone pts" if streak_bonus_now else "")
                                + f", balance: {new_balance} pts)."
                            )

            label_text = (
                f"{cat_name} task ({task_title})"
                if sub_type == "quest_task" and cat_name
                else (
                    "clothing selection verification picture"
                    if sub_type == "clothing_selection"
                    else ("verification picture" if sub_type == "verification" else f"{sub_type} picture")
                )
            )
            user_msg = (
                f"{praise_prefix}Your {label_text} was approved! "
                f"You earned {format_points_signed(pts, user_pts_label)} (Balance: {format_points_amount(new_balance, user_pts_label)})."
            )
            if bonus_lines:
                user_msg += "\n\n" + "\n".join(bonus_lines) + f"\nNew Balance: {format_points_amount(new_balance, user_pts_label)}."

            result = {
                "id": submission_id,
                "status": "approved",
                "already_reviewed": False,
                "points_awarded": pts,
                "bonus_awarded": bonus_awarded_now,
                "streak_bonus_awarded": streak_bonus_now,
                "quest_streak": new_streak,
                "user_name": user_name,
                "new_balance": new_balance,
            }
        else:
            conn.execute(
                "UPDATE submissions SET status = 'rejected', points_awarded = 0 WHERE id = ?",
                (submission_id,),
            )
            if sub_type == "quest_task" and quest_item_id:
                conn.execute(
                    "UPDATE daily_quest_items SET status = 'pending', submission_id = NULL, submitted_at = NULL WHERE id = ?",
                    (quest_item_id,),
                )
            elif sub_type == "clothing_selection":
                conn.execute(
                    "UPDATE users SET pending_clothing_selection_at = ?, updated_at = ? WHERE telegram_user_id = ?",
                    (utc_now_iso(), utc_now_iso(), uid),
                )
            label_text = (
                f"{cat_name} task"
                if sub_type == "quest_task" and cat_name
                else ("clothing selection verification picture" if sub_type == "clothing_selection" else f"{sub_type} picture")
            )
            clean_rej_reason = (rejection_reason or "").strip()
            reason_line = f"\nReason: {clean_rej_reason}\n" if clean_rej_reason else " "
            user_msg = f"Your {label_text} wasn't approved this time, so no points were awarded.{reason_line}You can submit another photo if you'd like!"
            result = {
                "id": submission_id,
                "status": "rejected",
                "already_reviewed": False,
                "points_awarded": 0,
                "user_name": user_name,
            }
        menu_markup = build_main_menu_markup(conn, uid)

    if client.configured and user_chat_id:
        try:
            await client.send_text(user_chat_id, user_msg, reply_markup=menu_markup)
        except Exception as exc:
            logger.error("Failed notifying user %s about submission review: %s", uid, exc)

    if admin_bonus_note and client.configured:
        await notify_admins_text(client, admin_bonus_note, log_label="quest bonus")

    if approve:
        sync_line = f"✅ Approved by {reviewer_name} ({format_points_signed(pts, user_pts_label)})"
    else:
        clean_r = (rejection_reason or "").strip()
        sync_line = f"❌ Rejected by {reviewer_name}" + (f" — Reason: {clean_r}" if clean_r else "")
    await sync_admin_review_messages(client, "submission", submission_id, sync_line)

    return result


async def handle_callback_query(
    callback: dict[str, Any], client: TelegramClient
) -> None:
    cb_id = callback["id"]
    data = callback.get("data", "")
    sender = callback.get("from", {})
    message = callback.get("message", {})
    chat_id = message.get("chat", {}).get("id")
    if not chat_id:
        await client.answer_callback_query(cb_id)
        return

    user_id, full_name, username = sender_display_info(sender)
    if ALLOWED_UPLOADER_IDS and user_id not in ALLOWED_UPLOADER_IDS:
        await client.answer_callback_query(
            cb_id, text="You're not on the allowed users list.", show_alert=True
        )
        return

    with get_db() as conn:
        user = upsert_user(conn, user_id, chat_id, full_name, username)
        settings = get_settings(conn)

    if data == "action:menu":
        await client.answer_callback_query(cb_id)
        await send_points_menu(client, chat_id, user_id)
        return

    if data == "action:menu_main":
        with get_db() as conn:
            conn.execute(
                "UPDATE users SET pending_upload_mode = NULL, updated_at = ? WHERE telegram_user_id = ?",
                (utc_now_iso(), user_id),
            )
            menu_markup = build_main_menu_markup(conn, user_id)
        await client.answer_callback_query(cb_id)
        await client.send_text(chat_id, "Main Menu — choose an option below:", reply_markup=menu_markup)
        return

    if data in ("action:menu_tasks", "action:menu_verify"):
        with get_db() as conn:
            _, items = get_active_quest_items(conn, user_id)
            verify_markup = build_verify_submenu_markup(conn, user_id)
        await client.answer_callback_query(cb_id)
        await client.send_text(chat_id, format_tasks_submenu_text(items), reply_markup=verify_markup)
        return

    if data == "action:claim_bonus_task":
        with get_db() as conn:
            quest, items = get_active_quest_items(conn, user_id)
            regular_items = [it for it in items if not it["is_bonus"] and not it["is_custom"]]
            if not quest or not regular_items or not all(it["status"] == "approved" for it in regular_items):
                await client.answer_callback_query(
                    cb_id,
                    text="Finish and get all of today's regular tasks approved first!",
                    show_alert=True,
                )
                return
            used_task_ids = {int(it["task_id"]) for it in items if it["task_id"] is not None}
            used_cat_ids = {int(it["category_id"]) for it in items if it["category_id"] is not None}
            candidates = conn.execute(
                """
                SELECT t.id AS task_id, t.title AS task_title, c.id AS category_id, c.name AS category_name
                FROM quest_tasks t
                JOIN quest_categories c ON c.id = t.category_id
                WHERE t.active = 1 AND c.active = 1
                  AND NOT EXISTS (
                      SELECT 1 FROM user_excluded_quest_categories x
                      WHERE x.telegram_user_id = ? AND x.category_id = c.id
                  )
                """,
                (user_id,),
            ).fetchall()
            # Prefer a category not yet assigned today; fallback to any unused task
            unused_cat_tasks = [c for c in candidates if int(c["category_id"]) not in used_cat_ids]
            unused_tasks = [c for c in candidates if int(c["task_id"]) not in used_task_ids]
            pool = unused_cat_tasks or unused_tasks
            if not pool:
                await client.answer_callback_query(
                    cb_id,
                    text="You've already done every available task today!",
                    show_alert=True,
                )
                return
            pick = random.choice(pool)
            bonus_afn, bonus_afid, bonus_aorig = pick_audio_for_task(conn, pick["task_id"], user_id)
            conn.execute(
                """
                INSERT INTO daily_quest_items (
                    quest_id, category_id, category_name, task_id, task_title, status, is_bonus, is_custom, audio_filename, audio_file_id, audio_original_name
                )
                VALUES (?, ?, ?, ?, ?, 'pending', 1, 0, ?, ?, ?)
                """,
                (quest["id"], pick["category_id"], pick["category_name"], pick["task_id"], pick["task_title"], bonus_afn, bonus_afid, bonus_aorig),
            )
            _, updated_items = get_active_quest_items(conn, user_id)
            verify_markup = build_verify_submenu_markup(conn, user_id)
        await client.answer_callback_query(cb_id, text="Bonus task added!")
        await client.send_text(
            chat_id,
            f"✨ Bonus Task Added!\n[{pick['category_name']}] {pick['task_title']}\n\n" + format_tasks_submenu_text(updated_items),
            reply_markup=verify_markup,
        )
        try:
            if bonus_afid:
                await client.send_audio_id(
                    chat_id,
                    bonus_afid,
                    caption=f"🎧 [{pick['category_name']}] {pick['task_title']}",
                    title=Path(bonus_aorig or "Audio").stem,
                )
            elif bonus_afn and (AUDIO_DIR / bonus_afn).exists():
                await client.send_audio_file(
                    chat_id,
                    AUDIO_DIR / bonus_afn,
                    caption=f"🎧 [{pick['category_name']}] {pick['task_title']}",
                    title=Path(bonus_aorig or bonus_afn).stem,
                    filename=bonus_aorig or bonus_afn,
                )
        except Exception as exc:
            logger.error("Failed sending bonus quest audio to user %s: %s", user_id, exc)
        handle = f" (@{username})" if username else ""
        await notify_admins_text(
            client,
            f"✨ {full_name}{handle} claimed a Bonus Task:\n[{pick['category_name']}] {pick['task_title']}",
            exclude_chat_id=chat_id,
            log_label="bonus task alert",
        )
        return

    if data == "action:menu_clothing":
        with get_db() as conn:
            if not is_clothing_upload_enabled(conn, user_id):
                menu_markup = build_main_menu_markup(conn, user_id)
                await client.answer_callback_query(cb_id, text="Clothing uploads are currently turned off.", show_alert=True)
                await client.send_text(
                    chat_id,
                    "👗 Clothing uploads are currently turned off by the admin. If you're submitting a verification photo, tap 📸 Verify Clothing Selection or 📋 Tasks below instead!",
                    reply_markup=menu_markup,
                )
                return
            has_sel = has_pending_clothing_selection(conn, user_id)
            clothing_markup = build_clothing_submenu_markup(conn, user_id)
        if has_sel:
            wardrobe_text = (
                "👗 Clothing Wardrobe\n\n"
                "• Tap 📸 Verify Clothing Selection to submit proof of your selected outfit.\n"
                "• Tap 📷 Upload clothing ONLY to add a new item to your clothing album (NOT sent for verification or points)."
            )
        else:
            wardrobe_text = (
                "👗 Clothing Wardrobe\n\n"
                "Photos uploaded here go straight into your clothing album (they are NOT sent for verification or points)."
            )
        await client.answer_callback_query(cb_id)
        await client.send_text(
            chat_id,
            wardrobe_text,
            reply_markup=clothing_markup,
        )
        return

    if data == "action:upload_clothing_selection_verify":
        with get_db() as conn:
            conn.execute(
                "UPDATE users SET pending_upload_mode = 'clothing_selection_verification', updated_at = ? WHERE telegram_user_id = ?",
                (utc_now_iso(), user_id),
            )
        v_pts = settings.get("verification_points", 1)
        await client.answer_callback_query(cb_id)
        await client.send_text(
            chat_id,
            f"Ready for your clothing selection verification picture! Send the photo now — it stays private, will NOT be added to your clothing album, and earns +{v_pts} pt{'s' if v_pts != 1 else ''} once approved. (Send /cancel to cancel.)",
        )
        return

    if data == "action:upload_clothing":
        with get_db() as conn:
            if not is_clothing_upload_enabled(conn, user_id):
                menu_markup = build_main_menu_markup(conn, user_id)
                await client.answer_callback_query(cb_id, text="Clothing uploads are currently turned off.", show_alert=True)
                await client.send_text(
                    chat_id,
                    "👗 Clothing uploads are currently turned off by the admin. If you're submitting a verification photo, tap 📸 Verify Clothing Selection or 📋 Tasks below instead!",
                    reply_markup=menu_markup,
                )
                return
            conn.execute(
                "UPDATE users SET pending_upload_mode = 'clothing', updated_at = ? WHERE telegram_user_id = ?",
                (utc_now_iso(), user_id),
            )
        await client.answer_callback_query(cb_id)
        await client.send_text(
            chat_id,
            "Ready for your clothing picture! Send the photo now to add it directly to your album. (Send /cancel to cancel.)",
        )
        return

    if data == "action:upload_verification":
        with get_db() as conn:
            conn.execute(
                "UPDATE users SET pending_upload_mode = 'verification', updated_at = ? WHERE telegram_user_id = ?",
                (utc_now_iso(), user_id),
            )
        v_pts = settings.get("verification_points", 1)
        await client.answer_callback_query(cb_id)
        await client.send_text(
            chat_id,
            f"Ready for your verification picture! Send the photo now — it stays private and earns +{v_pts} pt{'s' if v_pts != 1 else ''} once approved. (Send /cancel to cancel.)",
        )
        return

    if data == "action:admin_give_points":
        if not is_admin_actor(chat_id, user_id):
            await client.answer_callback_query(cb_id, text="Only admins can give points.", show_alert=True)
            return
        with get_db() as conn:
            urows = conn.execute(
                "SELECT telegram_user_id, display_name, username, points, points_label FROM users ORDER BY display_name COLLATE NOCASE ASC"
            ).fetchall()
        if not urows:
            await client.answer_callback_query(cb_id, text="No users found yet.", show_alert=True)
            return
        kb = []
        for u in urows:
            ulbl = get_user_points_label(raw_label=u["points_label"] if "points_label" in u.keys() else "")
            kb.append([
                {
                    "text": f"👤 {u['display_name']} ({format_points_amount(int(u['points']), ulbl)})",
                    "callback_data": f"admin_give_user:{u['telegram_user_id']}",
                }
            ])
        kb.append([{"text": "Cancel", "callback_data": "admin_give_cancel"}])
        await client.answer_callback_query(cb_id)
        await client.send_text(
            chat_id,
            "🎁 Who would you like to give points to?\n(Tip: you can also use /givepoints <name> <amount> <reason>)",
            reply_markup={"inline_keyboard": kb},
        )
        return

    if data == "admin_give_cancel":
        with get_db() as conn:
            conn.execute("DELETE FROM bot_state WHERE key = ?", (f"admin_give_points:{user_id}",))
            conn.execute("DELETE FROM bot_state WHERE key = ?", (f"admin_reject_reason:{user_id}",))
        await client.answer_callback_query(cb_id, text="Cancelled.")
        await client.send_text(chat_id, "Cancelled giving points.")
        return

    if data.startswith("admin_give_user:"):
        if not is_admin_actor(chat_id, user_id):
            await client.answer_callback_query(cb_id, text="Only admins can give points.", show_alert=True)
            return
        target_uid = data.split(":", 1)[1].strip()
        with get_db() as conn:
            tuser = conn.execute(
                "SELECT telegram_user_id, display_name, points, points_label FROM users WHERE telegram_user_id = ?",
                (target_uid,),
            ).fetchone()
            if not tuser:
                await client.answer_callback_query(cb_id, text="User not found.", show_alert=True)
                return
            ulbl = get_user_points_label(raw_label=tuser["points_label"] if "points_label" in tuser.keys() else "")
            state_val = json.dumps({"step": "amount", "target_user_id": target_uid})
            conn.execute(
                "INSERT INTO bot_state(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (f"admin_give_points:{user_id}", state_val),
            )
        await client.answer_callback_query(cb_id)
        await client.send_text(
            chat_id,
            f"🎁 Giving {ulbl} to {tuser['display_name']} (Balance: {format_points_amount(int(tuser['points']), ulbl)}).\n\n"
            f"Send the number of {ulbl} (e.g. 5 or -2), or send amount + reason in one message (e.g. 5 Great job today!).\n"
            f"Send /cancel to cancel.",
        )
        return

    if data == "action:done_audio_capture":
        with get_db() as conn:
            conn.execute("DELETE FROM bot_state WHERE key = 'admin_audio_capture'")
        await client.answer_callback_query(cb_id, text="Finished adding audio!")
        await client.send_text(chat_id, "✅ Done capturing audio files.")
        return

    if data.startswith("action:play_audio:"):
        try:
            quest_item_id = int(data.split(":", 2)[2])
        except (IndexError, ValueError):
            await client.answer_callback_query(cb_id, text="Invalid audio item.", show_alert=True)
            return
        with get_db() as conn:
            item = conn.execute(
                """
                SELECT qi.*, dq.telegram_user_id
                FROM daily_quest_items qi
                JOIN daily_quests dq ON dq.id = qi.quest_id
                WHERE qi.id = ?
                """,
                (quest_item_id,),
            ).fetchone()
        afid = (item["audio_file_id"] or "").strip() if (item and "audio_file_id" in item.keys()) else ""
        afn = (item["audio_filename"] or "").strip() if (item and "audio_filename" in item.keys()) else ""
        if not item or str(item["telegram_user_id"]) != user_id or (not afid and not afn):
            await client.answer_callback_query(cb_id, text="Audio file not found.", show_alert=True)
            return
        aorig = (item["audio_original_name"] or afn or "Audio")
        if afid:
            await client.answer_callback_query(cb_id, text="Sending audio...")
            await client.send_audio_id(
                chat_id,
                afid,
                caption=f"🎧 [{item['category_name']}] {item['task_title']}",
                title=Path(aorig).stem,
            )
            return
        apath = AUDIO_DIR / afn
        if not apath.exists():
            await client.answer_callback_query(cb_id, text="Audio file missing on server.", show_alert=True)
            return
        await client.answer_callback_query(cb_id, text="Sending audio...")
        await client.send_audio_file(
            chat_id,
            apath,
            caption=f"🎧 [{item['category_name']}] {item['task_title']}",
            title=Path(aorig).stem,
            filename=aorig,
        )
        return

    if data.startswith("action:verify_task:"):
        try:
            quest_item_id = int(data.split(":", 2)[2])
        except (IndexError, ValueError):
            await client.answer_callback_query(cb_id, text="Invalid task.", show_alert=True)
            return
        now_iso = utc_now_iso()
        with get_db() as conn:
            item = conn.execute(
                """
                SELECT qi.*, dq.telegram_user_id, dq.window_end
                FROM daily_quest_items qi
                JOIN daily_quests dq ON dq.id = qi.quest_id
                WHERE qi.id = ?
                """,
                (quest_item_id,),
            ).fetchone()
            if not item or str(item["telegram_user_id"]) != user_id:
                await client.answer_callback_query(cb_id, text="Task not found.", show_alert=True)
                return
            if item["status"] == "approved":
                await client.answer_callback_query(cb_id, text="You already completed this task!", show_alert=True)
                return
            if item["status"] == "expired" or (item["window_end"] and item["window_end"] <= now_iso):
                if item["status"] == "pending":
                    conn.execute("UPDATE daily_quest_items SET status = 'expired' WHERE id = ?", (quest_item_id,))
                menu_markup = build_main_menu_markup(conn, user_id)
                await client.answer_callback_query(
                    cb_id,
                    text="This quest has expired! Open 📋 Tasks for today's active tasks.",
                    show_alert=True,
                )
                await client.send_text(
                    chat_id,
                    "⏰ That quest has expired (quests expire after 24 hours). Tap 📋 Tasks below for your current tasks:",
                    reply_markup=menu_markup,
                )
                return
            conn.execute(
                "UPDATE users SET pending_upload_mode = ?, updated_at = ? WHERE telegram_user_id = ?",
                (f"quest_task:{quest_item_id}", utc_now_iso(), user_id),
            )
        await client.answer_callback_query(cb_id)
        await client.send_text(
            chat_id,
            f"Ready to verify [{item['category_name']}]: {item['task_title']}\nSend your private verification photo or short video now (+1 to +3 pts when approved). (Send /cancel to cancel.)",
        )
        return

    if data == "action:rewards":
        with get_db() as conn:
            choices = roll_reward_choices(conn, user_id, force_reroll=False)
            fresh_user = conn.execute(
                "SELECT points, gamble_success_streak FROM users WHERE telegram_user_id = ?", (user_id,)
            ).fetchone()
            can_up = find_upgrade_candidate(conn, [int(r["id"]) for r in choices]) is not None
            u_costs = {int(r["id"]): get_user_reward_pricing(conn, user_id, r)[0] for r in choices}
        await client.answer_callback_query(cb_id)
        pts_label = get_user_points_label(user_id=user_id)
        text, markup = build_rewards_message(
            int(fresh_user["points"]), choices, settings, int(fresh_user["gamble_success_streak"]), can_up, u_costs, pts_label
        )
        await client.send_text(chat_id, text, reply_markup=markup)
        return

    if data == "action:reroll":
        reroll_cost = settings["reroll_cost"]
        with get_db() as conn:
            fresh_user = conn.execute(
                "SELECT points FROM users WHERE telegram_user_id = ?", (user_id,)
            ).fetchone()
            cur_pts = int(fresh_user["points"])
            if cur_pts < reroll_cost:
                await client.answer_callback_query(
                    cb_id,
                    text=f"You need {reroll_cost} pts to re-roll (you have {cur_pts} pts).",
                    show_alert=True,
                )
                return
            if reroll_cost > 0:
                cur_pts = adjust_user_points(conn, user_id, -reroll_cost, "Re-rolled reward choices")
            choices = roll_reward_choices(conn, user_id, force_reroll=True)
            can_up = find_upgrade_candidate(conn, [int(r["id"]) for r in choices]) is not None
            u_costs = {int(r["id"]): get_user_reward_pricing(conn, user_id, r)[0] for r in choices}

        await client.answer_callback_query(cb_id, text="Rolled 3 new reward choices!")
        text, markup = build_rewards_message(cur_pts, choices, settings, 0, can_up, u_costs, get_user_points_label(user_id=user_id))
        await client.send_text(chat_id, text, reply_markup=markup)
        return

    if data == "action:gamble":
        gamble_cost = settings["gamble_cost"]
        with get_db() as conn:
            choices = roll_reward_choices(conn, user_id, force_reroll=False)
            current_ids = [int(r["id"]) for r in choices]
            fresh_user = conn.execute(
                "SELECT points, gamble_success_streak FROM users WHERE telegram_user_id = ?", (user_id,)
            ).fetchone()
            cur_pts = int(fresh_user["points"])
            streak = int(fresh_user["gamble_success_streak"])

            if cur_pts < gamble_cost:
                await client.answer_callback_query(
                    cb_id,
                    text=f"You need {gamble_cost} pts to gamble (you have {cur_pts} pts).",
                    show_alert=True,
                )
                return

            upgrade_candidate = find_upgrade_candidate(conn, current_ids)
            if not upgrade_candidate:
                await client.answer_callback_query(
                    cb_id,
                    text="None of your 3 current choices can be upgraded further!",
                    show_alert=True,
                )
                return

            win_chance = get_gamble_success_chance(settings, streak)
            if gamble_cost > 0:
                cur_pts = adjust_user_points(conn, user_id, -gamble_cost, f"Gambled for reward upgrade ({win_chance}% chance)")

            roll_val = random.random() * 100.0
            succeeded = roll_val < win_chance

            if succeeded:
                slot_idx, old_row, new_row = upgrade_candidate
                current_ids[slot_idx] = int(new_row["id"])
                streak += 1
                conn.execute(
                    "UPDATE users SET current_reward_choices = ?, gamble_success_streak = ?, updated_at = ? WHERE telegram_user_id = ?",
                    (json.dumps(current_ids), streak, utc_now_iso(), user_id),
                )
                active_by_id = {
                    int(r["id"]): r
                    for r in conn.execute("SELECT * FROM rewards WHERE active = 1").fetchall()
                }
                updated_choices = [active_by_id[i] for i in current_ids if i in active_by_id]
                can_up = find_upgrade_candidate(conn, current_ids) is not None
                old_lbl = RARITY_LABELS.get(normalize_rarity(old_row["rarity"]), "Basic")
                new_lbl = RARITY_LABELS.get(normalize_rarity(new_row["rarity"]), "Uncommon")
                header = (
                    f"Upgrade SUCCESS! (Odds were {win_chance}%)\n"
                    f"Upgraded [{old_lbl}] {old_row['title']} -> [{new_lbl}] {new_row['title']}!\n\n"
                )
            else:
                updated_choices = choices
                can_up = find_upgrade_candidate(conn, current_ids) is not None
                header = (
                    f"Upgrade FAILED! (Needed under {win_chance}%, rolled {int(roll_val) + 1}%)\n"
                    f"You spent {gamble_cost} pts and your 3 choices stayed the same.\n\n"
                )
            u_costs = {int(r["id"]): get_user_reward_pricing(conn, user_id, r)[0] for r in updated_choices}

        await client.answer_callback_query(
            cb_id, text="Upgrade succeeded!" if succeeded else "Upgrade failed!"
        )
        body, markup = build_rewards_message(cur_pts, updated_choices, settings, streak, can_up, u_costs, get_user_points_label(user_id=user_id))
        await client.send_text(chat_id, header + body, reply_markup=markup)
        return

    if data == "action:history":
        with get_db() as conn:
            fresh_user = conn.execute(
                "SELECT points, points_label FROM users WHERE telegram_user_id = ?", (user_id,)
            ).fetchone()
            txns = conn.execute(
                """
                SELECT delta, reason, created_at
                FROM point_transactions
                WHERE telegram_user_id = ?
                ORDER BY id DESC
                LIMIT 10
                """,
                (user_id,),
            ).fetchall()
        pts_label = get_user_points_label(raw_label=fresh_user["points_label"] if (fresh_user and "points_label" in fresh_user.keys()) else "")
        await client.answer_callback_query(cb_id)
        if not txns:
            msg = f"Your {pts_label} Balance: {format_points_amount(int(fresh_user['points']), pts_label)}\n\nNo activity yet."
        else:
            lines = [f"Your {pts_label} Balance: {format_points_amount(int(fresh_user['points']), pts_label)}", "", "Recent activity:"]
            for t in txns:
                lines.append(f"• {format_points_signed(int(t['delta']), pts_label)} — {t['reason']}")
            msg = "\n".join(lines)
        await client.send_text(
            chat_id,
            msg,
            reply_markup={"inline_keyboard": [[{"text": "Back to Menu", "callback_data": "action:menu"}]]},
        )
        return

    if data.startswith("redeem:"):
        try:
            reward_id = int(data.split(":", 1)[1])
        except ValueError:
            await client.answer_callback_query(cb_id, text="Invalid reward.", show_alert=True)
            return

        with get_db() as conn:
            fresh_user = conn.execute(
                "SELECT points, current_reward_choices, display_name, username FROM users WHERE telegram_user_id = ?",
                (user_id,),
            ).fetchone()
            allowed_ids: list[int] = []
            if fresh_user and fresh_user["current_reward_choices"]:
                try:
                    allowed_ids = [int(i) for i in json.loads(fresh_user["current_reward_choices"])]
                except (ValueError, TypeError):
                    allowed_ids = []

            if reward_id not in allowed_ids:
                await client.answer_callback_query(
                    cb_id,
                    text="That reward is no longer in your current 3 choices. Tap Select a Reward to refresh.",
                    show_alert=True,
                )
                return

            reward = conn.execute(
                "SELECT * FROM rewards WHERE id = ? AND active = 1", (reward_id,)
            ).fetchone()
            if not reward:
                await client.answer_callback_query(
                    cb_id, text="That reward is no longer available.", show_alert=True
                )
                return

            cur_pts = int(fresh_user["points"])
            cost, user_base_cost, user_times = get_user_reward_pricing(conn, user_id, reward)
            if cur_pts < cost:
                await client.answer_callback_query(
                    cb_id,
                    text=f"Not enough points! Need {cost} pts, you have {cur_pts} pts.",
                    show_alert=True,
                )
                return

            new_balance = adjust_user_points(
                conn, user_id, -cost, f"Redeemed reward: {reward['title']}"
            )
            now = utc_now_iso()
            cost_inc = settings["reward_cost_increment"]
            next_cost = cost + cost_inc
            conn.execute(
                """
                INSERT INTO user_reward_prices (telegram_user_id, reward_id, cost, base_cost, times_redeemed)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(telegram_user_id, reward_id) DO UPDATE SET
                    cost = excluded.cost,
                    times_redeemed = user_reward_prices.times_redeemed + 1
                """,
                (user_id, reward_id, next_cost, user_base_cost, user_times + 1),
            )
            conn.execute(
                "UPDATE rewards SET times_redeemed = times_redeemed + 1 WHERE id = ?",
                (reward_id,),
            )
            conn.execute(
                """
                INSERT INTO reward_redemptions (telegram_user_id, reward_id, reward_title, cost, redeemed_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (user_id, reward_id, reward["title"], cost, now),
            )
            # Clear locked choices so next visit generates 3 fresh choices
            conn.execute(
                "UPDATE users SET current_reward_choices = NULL, gamble_success_streak = 0, updated_at = ? WHERE telegram_user_id = ?",
                (now, user_id),
            )

        freeze_note = ""
        admin_freeze_note = ""
        if "grants_streak_freeze" in reward.keys() and reward["grants_streak_freeze"]:
            with get_db() as conn:
                conn.execute(
                    "UPDATE users SET streak_freezes = streak_freezes + 1, updated_at = ? WHERE telegram_user_id = ?",
                    (now, user_id),
                )
                new_freezes = int(
                    conn.execute("SELECT streak_freezes FROM users WHERE telegram_user_id = ?", (user_id,)).fetchone()["streak_freezes"]
                )
                conn.execute(
                    "UPDATE reward_redemptions SET fulfilled = 1 WHERE telegram_user_id = ? AND reward_id = ? AND redeemed_at = ?",
                    (user_id, reward_id, now),
                )
            freeze_note = f"\n\n🧊 Streak Freeze added! You now have {new_freezes} freeze{'s' if new_freezes != 1 else ''} ready — if you ever miss a day, your streak will be saved automatically!"
            admin_freeze_note = f"\n🧊 Streak Freeze granted automatically (User now has {new_freezes})"

        lockbox_code_note = ""
        admin_lockbox_note = ""
        if reward["includes_lockbox_code"]:
            with get_db() as conn:
                u_lb = conn.execute(
                    "SELECT lockbox_device_id, timezone FROM users WHERE telegram_user_id = ?", (user_id,)
                ).fetchone()
                dev_id = (u_lb["lockbox_device_id"] if u_lb else "") or ""
                user_tz = (u_lb["timezone"] if (u_lb and "timezone" in u_lb.keys() and u_lb["timezone"]) else DEFAULT_USER_TIMEZONE)
                user_igloo = get_igloo_client_for_user(conn, user_id)
            if dev_id and user_igloo.configured:
                try:
                    pin_info = await user_igloo.create_onetime_pin(dev_id, access_name=f"Reward: {reward['title']}", tz_name=user_tz)
                    pin_code = pin_info["pin"]
                    with get_db() as conn:
                        conn.execute(
                            """
                            INSERT INTO lockbox_requests (telegram_user_id, device_id, reason, status, pin_code, created_at, resolved_at)
                            VALUES (?, ?, ?, 'reward_issued', ?, ?, ?)
                            """,
                            (user_id, dev_id, f"Reward: {reward['title']}", pin_code, now, now),
                        )
                    exp_note = f"Active now — valid until {pin_info['expires_label']}." if pin_info.get("expires_label") else "Active now." ; lockbox_code_note = f"\n\n🔑 Lockbox Access Code: {pin_code}\n({exp_note})"
                    admin_lockbox_note = f"\n🔑 Lockbox Code Issued: {pin_code} (Device: {dev_id})"
                except Exception as exc:
                    logger.error("Failed generating reward lockbox code for user %s: %s", user_id, exc)
                    lockbox_code_note = "\n\n(Could not auto-generate your lockbox code right now — the admin has been notified.)"
                    admin_lockbox_note = f"\n⚠️ Lockbox code generation failed: {exc}"
            else:
                admin_lockbox_note = "\n(Reward includes lockbox code, but no device ID is assigned to this user.)"

        with get_db() as conn:
            menu_markup = build_main_menu_markup(conn, user_id)

        await client.answer_callback_query(cb_id, text=f"Selected: {reward['title']}!")
        await client.send_text(
            chat_id,
            f"Reward selected: {reward['title']} (-{cost} pts)\n"
            f"Remaining balance: {new_balance} pts\n"
            f"(Next time this reward appears, its cost will be {next_cost} pts.)"
            f"{freeze_note}{lockbox_code_note}\n\n"
            f"I've notified the admin!",
            reply_markup=menu_markup,
        )

        # Notify all admins about the selected reward
        handle = f" (@{username})" if username else ""
        admin_prompt = (
            f"Reward Selected!\n\n"
            f"User: {full_name}{handle}\n"
            f"Reward: {reward['title']} ({cost} pts)\n"
            f"New Reward Cost: {next_cost} pts (+{cost_inc})\n"
            f"Remaining Balance: {new_balance} pts"
            f"{admin_freeze_note}{admin_lockbox_note}"
        )
        await notify_admins_text(client, admin_prompt, log_label="reward redemption")
        return

    if data == "action:request_lockbox":
        with get_db() as conn:
            u_lb = conn.execute(
                "SELECT lockbox_device_id FROM users WHERE telegram_user_id = ?", (user_id,)
            ).fetchone()
            dev_id = (u_lb["lockbox_device_id"] if u_lb else "") or ""
            user_igloo = get_igloo_client_for_user(conn, user_id)
            menu_markup = build_main_menu_markup(conn, user_id)
        if not dev_id:
            await client.answer_callback_query(cb_id, text="No lockbox is assigned to your account.", show_alert=True)
            return
        if not user_igloo.configured:
            await client.answer_callback_query(cb_id, text="Lockbox API is not configured yet.", show_alert=True)
            return

        now = utc_now_iso()
        with get_db() as conn:
            tz_row = conn.execute("SELECT timezone FROM users WHERE telegram_user_id = ?", (user_id,)).fetchone()
        user_tz = (tz_row["timezone"] if (tz_row and tz_row["timezone"]) else DEFAULT_USER_TIMEZONE)
        if is_lockbox_approval_hours(now_for_user(user_tz)):
            with get_db() as conn:
                cur = conn.execute(
                    """
                    INSERT INTO lockbox_requests (telegram_user_id, device_id, reason, status, pin_code, created_at)
                    VALUES (?, ?, 'Direct request (9AM-10PM ET)', 'pending', '', ?)
                    """,
                    (user_id, dev_id, now),
                )
                req_id = cur.lastrowid
            await client.answer_callback_query(cb_id, text="Request sent to admin!")
            await client.send_text(
                chat_id,
                "🔑 Your lockbox key request has been sent to the admin for approval!",
                reply_markup=menu_markup,
            )
            handle = f" (@{username})" if username else ""
            markup = {
                "inline_keyboard": [
                    [
                        {"text": "Approve (Send Code)", "callback_data": f"approve_lock:{req_id}"},
                        {"text": "Deny", "callback_data": f"deny_lock:{req_id}"},
                    ]
                ]
            }
            lb_msg_text = f"🔑 Lockbox Key Request from {full_name}{handle}\nDevice: {dev_id}\nApprove to generate & send a one-time code:"
            for aid in get_admin_chat_ids():
                try:
                    sent_res = await client.send_text(aid, lb_msg_text, reply_markup=markup)
                    if isinstance(sent_res, dict) and sent_res.get("message_id"):
                        record_admin_review_message("lockbox_request", req_id, aid, sent_res["message_id"], lb_msg_text, is_caption=False)
                except Exception as exc:
                    logger.error("Failed notifying admin %s about lockbox request: %s", aid, exc)
            return
        else:
            try:
                pin_info = await user_igloo.create_onetime_pin(dev_id, access_name=f"Auto: {full_name}", tz_name=user_tz)
                pin_code = pin_info["pin"]
            except Exception as exc:
                logger.error("After-hours lockbox PIN error for user %s: %s", user_id, exc)
                await client.answer_callback_query(cb_id, text="Could not generate lockbox code.", show_alert=True)
                await client.send_text(chat_id, "Sorry, I couldn't generate a lockbox code right now. Please try again or contact the admin.")
                await notify_admins_text(
                    client,
                    f"⚠️ Lockbox PIN error for {full_name} (device {dev_id}):\n{str(exc)[:400]}",
                    log_label="lockbox PIN error",
                )
                return
            with get_db() as conn:
                conn.execute(
                    """
                    INSERT INTO lockbox_requests (telegram_user_id, device_id, reason, status, pin_code, created_at, resolved_at)
                    VALUES (?, ?, 'Auto-issued (after hours)', 'auto_approved', ?, ?, ?)
                    """,
                    (user_id, dev_id, pin_code, now, now),
                )
            await client.answer_callback_query(cb_id, text="Lockbox code generated!")
            await client.send_text(
                chat_id,
                f"🔑 Your lockbox access code is: {pin_code}\n(" + (f"Active now — valid until {pin_info['expires_label']}." if pin_info.get("expires_label") else "Active now.") + ")",
                reply_markup=menu_markup,
            )
            handle = f" (@{username})" if username else ""
            await notify_admins_text(
                client,
                f"🔑 Auto-issued after-hours lockbox code to {full_name}{handle}\nDevice: {dev_id}\nCode: {pin_code}",
                log_label="auto lockbox code",
            )
            return

    if data.startswith("approve_lock:") or data.startswith("deny_lock:"):
        is_admin = is_admin_actor(chat_id, user_id)
        if not is_admin:
            await client.answer_callback_query(cb_id, text="Only the admin can approve or deny lockbox requests.", show_alert=True)
            return
        approve = data.startswith("approve_lock:")
        try:
            req_id = int(data.split(":", 1)[1])
        except ValueError:
            await client.answer_callback_query(cb_id, text="Invalid lockbox request.", show_alert=True)
            return
        try:
            res = await review_lockbox_request(req_id, approve=approve, client=client, reviewer_name=full_name)
        except HTTPException as exc:
            await client.answer_callback_query(cb_id, text=str(exc.detail)[:180], show_alert=True)
            return
        if res["already_reviewed"]:
            await client.answer_callback_query(cb_id, text=f"Already {res['status']}.", show_alert=True)
            return
        if approve:
            await client.answer_callback_query(cb_id, text=f"Approved! Sent code {res['pin_code']}.")
            await client.send_text(
                chat_id,
                f"🔑 Approved {res['user_name']}'s lockbox request — sent one-time code: {res['pin_code']}",
            )
        else:
            await client.answer_callback_query(cb_id, text="Denied lockbox request.")
            await client.send_text(chat_id, f"Denied {res['user_name']}'s lockbox request.")
        return

    if data.startswith("reject_sub_cancel:"):
        with get_db() as conn:
            conn.execute("DELETE FROM bot_state WHERE key = ?", (f"admin_reject_reason:{user_id}",))
        await client.answer_callback_query(cb_id, text="Cancelled.")
        await client.send_text(chat_id, "Cancelled rejection — submission is still pending.")
        return

    if data.startswith("reject_sub_now:"):
        if not is_admin_actor(chat_id, user_id):
            await client.answer_callback_query(cb_id, text="Only the admin can reject photos.", show_alert=True)
            return
        try:
            sub_id = int(data.split(":", 1)[1])
        except ValueError:
            await client.answer_callback_query(cb_id, text="Invalid submission.", show_alert=True)
            return
        with get_db() as conn:
            conn.execute("DELETE FROM bot_state WHERE key = ?", (f"admin_reject_reason:{user_id}",))
        try:
            res = await review_submission(sub_id, approve=False, client=client, reviewer_name=full_name)
        except HTTPException:
            await client.answer_callback_query(cb_id, text="Submission not found.", show_alert=True)
            return
        if res["already_reviewed"]:
            await client.answer_callback_query(cb_id, text=f"Already {res['status']}.", show_alert=True)
            return
        await client.answer_callback_query(cb_id, text="Rejected (0 pts awarded).")
        await client.send_text(chat_id, f"Rejected {res['user_name']}'s submission (no points awarded).")
        return

    if data.startswith("approve_sub:") or data.startswith("reject_sub:"):
        is_admin = is_admin_actor(chat_id, user_id)
        if not is_admin:
            await client.answer_callback_query(cb_id, text="Only the admin can approve or reject photos.", show_alert=True)
            return
        approve = data.startswith("approve_sub:")
        parts = data.split(":")
        points_override: Optional[int] = None
        try:
            sub_id = int(parts[1])
            if approve and len(parts) >= 3:
                points_override = int(parts[2])
                if points_override < 0 or points_override > 1000:
                    raise ValueError("points out of range")
        except (IndexError, ValueError):
            await client.answer_callback_query(cb_id, text="Invalid submission.", show_alert=True)
            return
        if not approve:
            with get_db() as conn:
                srow = conn.execute("SELECT status FROM submissions WHERE id = ?", (sub_id,)).fetchone()
                if not srow:
                    await client.answer_callback_query(cb_id, text="Submission not found.", show_alert=True)
                    return
                if srow["status"] != "pending":
                    await client.answer_callback_query(cb_id, text=f"Already {srow['status']}.", show_alert=True)
                    return
                conn.execute(
                    "INSERT INTO bot_state(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (f"admin_reject_reason:{user_id}", json.dumps({"submission_id": sub_id, "admin_name": full_name})),
                )
            await client.answer_callback_query(cb_id)
            await client.send_text(
                chat_id,
                "📝 Reply with a rejection reason to send to the user (e.g. 'Lighting too dark'), or tap below to reject without a reason:",
                reply_markup={
                    "inline_keyboard": [
                        [
                            {"text": "❌ Reject without reason", "callback_data": f"reject_sub_now:{sub_id}"},
                            {"text": "Cancel", "callback_data": f"reject_sub_cancel:{sub_id}"},
                        ]
                    ]
                },
            )
            return
        try:
            res = await review_submission(
                sub_id, approve=True, client=client, points_override=points_override, reviewer_name=full_name
            )
        except HTTPException:
            await client.answer_callback_query(cb_id, text="Submission not found.", show_alert=True)
            return
        if res["already_reviewed"]:
            await client.answer_callback_query(cb_id, text=f"Already {res['status']}.", show_alert=True)
            return
        await client.answer_callback_query(cb_id, text=f"Approved! Awarded +{res['points_awarded']} pts.")
        await client.send_text(
            chat_id,
            f"Approved {res['user_name']}'s photo (+{res['points_awarded']} pts, new balance: {res['new_balance']} pts).",
        )
        return

    await client.answer_callback_query(cb_id)


async def handle_telegram_update(update: dict[str, Any], client: TelegramClient) -> None:
    if update.get("callback_query"):
        await handle_callback_query(update["callback_query"], client)
        return

    message = update.get("message") or update.get("channel_post")
    if not message:
        return

    chat = message.get("chat", {})
    chat_id = chat.get("id")
    sender = message.get("from", {})
    user_id, full_name, username = sender_display_info(sender)
    text = (message.get("text") or "").strip()

    if user_id:
        with get_db() as conn:
            upsert_user(conn, user_id, chat_id, full_name, username)

    if text.startswith("/id"):
        reply = (
            f"This chat's ID is: {chat_id}\n\n"
            f"• Use TARGET_CHAT_ID in .env for where gallery pictures get sent.\n"
            f"• Use ADMIN_CHAT_ID in .env for receiving verification pictures and reward prompts."
        )
        await client.send_text(chat_id, reply)
        return

    if text.startswith("/start"):
        reply = (
            f"Hi {full_name}! Here's what you can do:\n"
            f"• Send /menu or /points to upload clothing or verification pictures, earn points, and pick rewards.\n"
            f"• Send /id to view this chat's ID ({chat_id})."
        )
        await client.send_text(chat_id, reply, reply_markup=build_main_menu_markup())
        return

    if text.startswith("/menu") or text.startswith("/points") or text.startswith("/rewards"):
        if ALLOWED_UPLOADER_IDS and user_id not in ALLOWED_UPLOADER_IDS:
            await client.send_text(chat_id, "Sorry, you're not on the allowed users list for this bot.")
            return
        if text.startswith("/rewards"):
            with get_db() as conn:
                settings = get_settings(conn)
                choices = roll_reward_choices(conn, user_id, force_reroll=False)
                fresh_user = conn.execute(
                    "SELECT points, gamble_success_streak FROM users WHERE telegram_user_id = ?", (user_id,)
                ).fetchone()
                can_up = find_upgrade_candidate(conn, [int(r["id"]) for r in choices]) is not None
                u_costs = {int(r["id"]): get_user_reward_pricing(conn, user_id, r)[0] for r in choices}
            msg, markup = build_rewards_message(
                int(fresh_user["points"]), choices, settings, int(fresh_user["gamble_success_streak"]), can_up, u_costs
            )
            await client.send_text(chat_id, msg, reply_markup=markup)
        else:
            await send_points_menu(client, chat_id, user_id)
        return

    if text.startswith("/cancel"):
        with get_db() as conn:
            conn.execute(
                "UPDATE users SET pending_upload_mode = NULL, updated_at = ? WHERE telegram_user_id = ?",
                (utc_now_iso(), user_id),
            )
            conn.execute("DELETE FROM bot_state WHERE key = ?", (f"admin_give_points:{user_id}",))
            menu_markup = build_main_menu_markup(conn, user_id)
        await client.send_text(chat_id, "Cancelled.", reply_markup=menu_markup)
        return

    if text.startswith("/givepoints") or text.startswith("/award"):
        if not is_admin_actor(chat_id, user_id):
            await client.send_text(chat_id, "Only admins can give points.")
            return
        parts = text.split(None, 3)
        if len(parts) == 1:
            with get_db() as conn:
                urows = conn.execute(
                    "SELECT telegram_user_id, display_name, username, points, points_label FROM users ORDER BY display_name COLLATE NOCASE ASC"
                ).fetchall()
            if not urows:
                await client.send_text(chat_id, "No users found yet.")
                return
            kb = []
            for u in urows:
                ulbl = get_user_points_label(raw_label=u["points_label"] if "points_label" in u.keys() else "")
                kb.append([
                    {
                        "text": f"👤 {u['display_name']} ({format_points_amount(int(u['points']), ulbl)})",
                        "callback_data": f"admin_give_user:{u['telegram_user_id']}",
                    }
                ])
            kb.append([{"text": "Cancel", "callback_data": "admin_give_cancel"}])
            await client.send_text(
                chat_id,
                "🎁 Select a user to give points to:\n(Or use: /givepoints <name or @username> <amount> <reason>)",
                reply_markup={"inline_keyboard": kb},
            )
            return
        if len(parts) < 3:
            await client.send_text(
                chat_id,
                "Usage: /givepoints <@username or name> <amount> <reason>\n"
                "Example: /givepoints @alice 5 Extra helpful today\n"
                "Or send just /givepoints to pick a user with buttons.",
            )
            return
        target_query = parts[1].lstrip("@").strip().lower()
        try:
            delta_val = int(parts[2])
        except ValueError:
            await client.send_text(chat_id, "Please enter a valid whole number for the points amount (e.g. 5 or -2).")
            return
        if delta_val == 0:
            await client.send_text(chat_id, "Amount cannot be 0.")
            return
        reason_text = parts[3].strip() if len(parts) >= 4 else "Bonus from admin"
        with get_db() as conn:
            all_users = conn.execute(
                "SELECT telegram_user_id, display_name, username FROM users"
            ).fetchall()
        matched = [
            u for u in all_users
            if str(u["telegram_user_id"]).lower() == target_query
            or (u["username"] or "").lower() == target_query
            or (u["display_name"] or "").lower() == target_query
            or (u["display_name"] or "").lower().startswith(target_query)
        ]
        if not matched:
            await client.send_text(chat_id, f"Couldn't find a user matching '{parts[1]}'. Send /givepoints with no arguments to pick from a list.")
            return
        if len(matched) > 1:
            names = ", ".join(f"{u['display_name']}" + (f" (@{u['username']})" if u["username"] else "") for u in matched[:5])
            await client.send_text(chat_id, f"Multiple users matched '{parts[1]}': {names}. Use their @username or send /givepoints to pick from buttons.")
            return
        res = await grant_points_with_notification(matched[0]["telegram_user_id"], delta_val, reason_text, client=client)
        await client.send_text(
            chat_id,
            f"✅ Sent {format_points_signed(res['delta'], res['points_label'])} to {res['display_name']}!\n"
            f"Reason: {res['reason']}\n"
            f"New Balance: {format_points_amount(res['points'], res['points_label'])}",
        )
        return

    if text.startswith("/addreward"):
        is_admin = is_admin_actor(chat_id, user_id)
        if not is_admin:
            await client.send_text(chat_id, "Only the admin can add new rewards.")
            return
        parts = text.split(None, 2)
        if len(parts) < 3 or not parts[1].isdigit():
            await client.send_text(
                chat_id,
                "Usage: /addreward <starting_cost> [basic|uncommon|rare] <Reward Name> | <Optional Description>\n"
                "Example: /addreward 20 uncommon Coffee Treat | Any drink of your choice",
            )
            return
        starting_cost = int(parts[1])
        rest = parts[2].strip()
        rarity = "basic"
        rest_tokens = rest.split(None, 1)
        if len(rest_tokens) == 2 and rest_tokens[0].lower() in RARITY_ORDER:
            rarity = rest_tokens[0].lower()
            rest = rest_tokens[1].strip()
        if "|" in rest:
            r_title, r_desc = [s.strip() for s in rest.split("|", 1)]
        else:
            r_title, r_desc = rest, ""
        if not r_title:
            await client.send_text(chat_id, "Please include a reward name after the starting cost.")
            return
        with get_db() as conn:
            conn.execute(
                "INSERT INTO rewards (title, description, cost, base_cost, times_redeemed, rarity, active, created_at) VALUES (?, ?, ?, ?, 0, ?, 1, ?)",
                (r_title, r_desc, starting_cost, starting_cost, rarity, utc_now_iso()),
            )
        await client.send_text(
            chat_id,
            f"Added [{RARITY_LABELS[rarity]}] reward: {r_title} (Starting cost: {starting_cost} pts)",
        )
        return

    if text.startswith("/listrewards"):
        is_admin = is_admin_actor(chat_id, user_id)
        if not is_admin:
            await client.send_text(chat_id, "Only the admin can list all rewards.")
            return
        with get_db() as conn:
            rows = conn.execute("SELECT title, cost, base_cost, times_redeemed, rarity, active FROM rewards ORDER BY active DESC, id ASC").fetchall()
        if not rows:
            await client.send_text(chat_id, "No rewards configured yet. Use /addreward <cost> <name> to add one.")
            return
        lines = ["Reward List:"]
        for r in rows:
            status = "" if r["active"] else " [Paused]"
            lines.append(f"• [{RARITY_LABELS.get(normalize_rarity(r['rarity']), 'Basic')}] {r['title']} — {r['cost']} pts (start: {r['base_cost']}, picked {r['times_redeemed']}x){status}")
        await client.send_text(chat_id, "\n".join(lines))
        return

    # Admin interactive rejection reason reply
    if text and not text.startswith("/") and is_admin_actor(chat_id, user_id):
        with get_db() as conn:
            rej_row = conn.execute(
                "SELECT value FROM bot_state WHERE key = ?",
                (f"admin_reject_reason:{user_id}",),
            ).fetchone()
        if rej_row and rej_row["value"]:
            try:
                rej_state = json.loads(rej_row["value"])
            except Exception:
                rej_state = None
            if rej_state and rej_state.get("submission_id"):
                sub_id = int(rej_state["submission_id"])
                admin_name = rej_state.get("admin_name") or full_name
                with get_db() as conn:
                    conn.execute("DELETE FROM bot_state WHERE key = ?", (f"admin_reject_reason:{user_id}",))
                try:
                    res = await review_submission(
                        sub_id, approve=False, client=client, rejection_reason=text.strip(), reviewer_name=admin_name
                    )
                except HTTPException:
                    await client.send_text(chat_id, "Submission not found.")
                    return
                if res["already_reviewed"]:
                    await client.send_text(chat_id, f"That submission was already {res['status']}.")
                    return
                await client.send_text(
                    chat_id,
                    f"❌ Rejected {res['user_name']}'s submission (0 pts awarded).\nReason sent: {text.strip()}",
                )
                return

    # Admin interactive /givepoints text reply (amount / reason)
    if text and not text.startswith("/") and is_admin_actor(chat_id, user_id):
        with get_db() as conn:
            gp_row = conn.execute(
                "SELECT value FROM bot_state WHERE key = ?",
                (f"admin_give_points:{user_id}",),
            ).fetchone()
        if gp_row and gp_row["value"]:
            try:
                gp_state = json.loads(gp_row["value"])
            except Exception:
                gp_state = None
            if gp_state and gp_state.get("target_user_id"):
                target_uid = str(gp_state["target_user_id"])
                step = gp_state.get("step", "amount")
                if step == "amount":
                    toks = text.split(None, 1)
                    try:
                        delta_val = int(toks[0])
                    except ValueError:
                        await client.send_text(
                            chat_id,
                            "Please enter a whole number first (e.g. 5 or 5 Helped with chores), or send /cancel.",
                        )
                        return
                    if delta_val == 0:
                        await client.send_text(chat_id, "Amount cannot be 0. Enter a positive or negative number, or /cancel.")
                        return
                    if len(toks) > 1 and toks[1].strip():
                        with get_db() as conn:
                            conn.execute("DELETE FROM bot_state WHERE key = ?", (f"admin_give_points:{user_id}",))
                        res = await grant_points_with_notification(target_uid, delta_val, toks[1].strip(), client=client)
                        await client.send_text(
                            chat_id,
                            f"✅ Sent {format_points_signed(res['delta'], res['points_label'])} to {res['display_name']}!\n"
                            f"Reason: {res['reason']}\n"
                            f"New Balance: {format_points_amount(res['points'], res['points_label'])}",
                        )
                        return
                    with get_db() as conn:
                        tuser = conn.execute(
                            "SELECT display_name, points_label FROM users WHERE telegram_user_id = ?",
                            (target_uid,),
                        ).fetchone()
                        ulbl = get_user_points_label(raw_label=tuser["points_label"] if (tuser and "points_label" in tuser.keys()) else "")
                        tname = tuser["display_name"] if tuser else target_uid
                        new_state = json.dumps({"step": "reason", "target_user_id": target_uid, "delta": delta_val})
                        conn.execute(
                            "INSERT INTO bot_state(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                            (f"admin_give_points:{user_id}", new_state),
                        )
                    await client.send_text(
                        chat_id,
                        f"What's the reason for giving {tname} {format_points_signed(delta_val, ulbl)}? (Send /cancel to cancel.)",
                    )
                    return
                elif step == "reason":
                    delta_val = int(gp_state.get("delta", 0))
                    with get_db() as conn:
                        conn.execute("DELETE FROM bot_state WHERE key = ?", (f"admin_give_points:{user_id}",))
                    res = await grant_points_with_notification(target_uid, delta_val, text.strip(), client=client)
                    await client.send_text(
                        chat_id,
                        f"✅ Sent {format_points_signed(res['delta'], res['points_label'])} to {res['display_name']}!\n"
                        f"Reason: {res['reason']}\n"
                        f"New Balance: {format_points_amount(res['points'], res['points_label'])}",
                    )
                    return

    # Admin zero-storage Telegram audio capture for quest tasks
    admin_audio_obj = (
        message.get("audio")
        or message.get("voice")
        or (message.get("document") if str((message.get("document") or {}).get("mime_type", "")).startswith("audio/") else None)
    )
    if admin_audio_obj and is_admin_actor(chat_id, user_id):
        with get_db() as conn:
            cap_row = conn.execute("SELECT value FROM bot_state WHERE key = 'admin_audio_capture'").fetchone()
            if cap_row and cap_row["value"]:
                try:
                    cap_info = json.loads(cap_row["value"])
                except Exception:
                    cap_info = None
                if cap_info and cap_info.get("task_id"):
                    afid = admin_audio_obj["file_id"]
                    orig_name = (
                        admin_audio_obj.get("file_name")
                        or admin_audio_obj.get("title")
                        or (f"voice_{int(time.time())}.ogg" if message.get("voice") else f"audio_{int(time.time())}.mp3")
                    )
                    target_uid = str(cap_info.get("telegram_user_id") or "").strip()
                    conn.execute(
                        """
                        INSERT INTO quest_task_audio (task_id, telegram_user_id, local_filename, telegram_file_id, original_name, created_at)
                        VALUES (?, ?, '', ?, ?, ?)
                        """,
                        (int(cap_info["task_id"]), target_uid, afid, orig_name, utc_now_iso()),
                    )
                    target_label = cap_info.get("target_label") or "🎲 Random Pool (All Users)"
                    task_label = cap_info.get("task_title") or f"Task #{cap_info['task_id']}"
                    await client.send_text(
                        chat_id,
                        f"🎧 Saved '{orig_name}' to {task_label} ({target_label}) — stored on Telegram (0 bytes on Railway)!\n\nSend another audio file to add more, or tap Done when finished.",
                        reply_markup={"inline_keyboard": [[{"text": "✅ Done Adding Audio", "callback_data": "action:done_audio_capture"}]]},
                    )
                    return

    file_id = None
    file_unique_id = None
    is_video = False
    is_video_note = False

    if message.get("photo"):
        largest = message["photo"][-1]
        file_id = largest["file_id"]
        file_unique_id = largest["file_unique_id"]
    elif message.get("document") and str(message["document"].get("mime_type", "")).startswith("image/"):
        doc = message["document"]
        file_id = doc["file_id"]
        file_unique_id = doc["file_unique_id"]
    elif message.get("video"):
        vid = message["video"]
        file_id = vid["file_id"]
        file_unique_id = vid["file_unique_id"]
        is_video = True
    elif message.get("video_note"):
        vn = message["video_note"]
        file_id = vn["file_id"]
        file_unique_id = vn["file_unique_id"]
        is_video_note = True
    elif message.get("document") and str(message["document"].get("mime_type", "")).startswith("video/"):
        doc = message["document"]
        file_id = doc["file_id"]
        file_unique_id = doc["file_unique_id"]
        is_video = True

    if not file_id:
        return

    if ALLOWED_UPLOADER_IDS and user_id not in ALLOWED_UPLOADER_IDS:
        await client.send_text(chat_id, "Sorry, you're not on the allowed uploaders list for this bot.")
        return

    with get_db() as conn:
        user_row = conn.execute(
            "SELECT pending_upload_mode FROM users WHERE telegram_user_id = ?", (user_id,)
        ).fetchone()
        settings = get_settings(conn)

    upload_mode = (user_row["pending_upload_mode"] if user_row else None) or "clothing"
    caption = (message.get("caption") or "").strip()

    if upload_mode.startswith("quest_task:"):
        try:
            quest_item_id = int(upload_mode.split(":", 1)[1])
        except ValueError:
            quest_item_id = 0
        now_check = utc_now_iso()
        with get_db() as conn:
            item = conn.execute(
                """
                SELECT qi.*, dq.telegram_user_id, dq.window_end
                FROM daily_quest_items qi
                JOIN daily_quests dq ON dq.id = qi.quest_id
                WHERE qi.id = ?
                """,
                (quest_item_id,),
            ).fetchone()
        is_expired = bool(
            item
            and (item["status"] == "expired" or (item["window_end"] and item["window_end"] <= now_check))
        )
        if not item or str(item["telegram_user_id"]) != user_id or is_expired:
            with get_db() as conn:
                if item and is_expired and item["status"] == "pending":
                    conn.execute("UPDATE daily_quest_items SET status = 'expired' WHERE id = ?", (quest_item_id,))
                conn.execute(
                    "UPDATE users SET pending_upload_mode = NULL, updated_at = ? WHERE telegram_user_id = ?",
                    (now_check, user_id),
                )
                menu_markup = build_main_menu_markup(conn, user_id)
            msg_text = (
                "⏰ That quest has expired! Tap 📋 Tasks below for today's active tasks."
                if is_expired
                else "That quest task is no longer active. Please pick an option from /menu."
            )
            await client.send_text(chat_id, msg_text, reply_markup=menu_markup)
            return

        if is_video or is_video_note:
            local_filename = ""
        else:
            local_filename = await client.download_file(file_id, UPLOADS_DIR)
        now = utc_now_iso()
        with get_db() as conn:
            cur = conn.execute(
                """
                INSERT INTO submissions (
                    telegram_user_id, submission_type, local_filename, caption,
                    points_awarded, pending_points, status, quest_item_id, category_name, task_title, created_at
                ) VALUES (?, 'quest_task', ?, ?, 0, 1, 'pending', ?, ?, ?, ?)
                """,
                (user_id, local_filename, caption, quest_item_id, item["category_name"], item["task_title"], now),
            )
            sub_id = cur.lastrowid
            conn.execute(
                """
                UPDATE daily_quest_items
                SET status = 'submitted', submission_id = ?, submitted_at = ?
                WHERE id = ?
                """,
                (sub_id, now, quest_item_id),
            )
            conn.execute(
                "UPDATE users SET pending_upload_mode = NULL, updated_at = ? WHERE telegram_user_id = ?",
                (now, user_id),
            )
            menu_markup = build_main_menu_markup(conn, user_id)

        admin_ids = get_admin_chat_ids()
        if admin_ids:
            handle = f" (@{username})" if username else ""
            media_word = "video" if (is_video or is_video_note) else "photo"
            admin_cap = (
                f"Quest task {media_word} verification from {full_name}{handle}\n"
                f"Category: {item['category_name']}\n"
                f"Task: {item['task_title']}\n"
                f"Choose points to award:"
            )
            if caption:
                admin_cap += f"\nCaption: {caption}"
            for aid in admin_ids:
                try:
                    if is_video:
                        sent_res = await client.send_video_id(
                            aid,
                            file_id,
                            caption=admin_cap,
                            reply_markup=build_approval_markup(sub_id),
                        )
                        if isinstance(sent_res, dict) and sent_res.get("message_id"):
                            record_admin_review_message("submission", sub_id, aid, sent_res["message_id"], admin_cap, is_caption=True)
                    elif is_video_note:
                        await client.send_video_note_id(aid, file_id)
                        sent_res = await client.send_text(
                            aid,
                            admin_cap,
                            reply_markup=build_approval_markup(sub_id),
                        )
                        if isinstance(sent_res, dict) and sent_res.get("message_id"):
                            record_admin_review_message("submission", sub_id, aid, sent_res["message_id"], admin_cap, is_caption=False)
                    else:
                        sent_res = await client.send_photo_file(
                            aid,
                            UPLOADS_DIR / local_filename,
                            caption=admin_cap,
                            reply_markup=build_approval_markup(sub_id),
                        )
                        if isinstance(sent_res, dict) and sent_res.get("message_id"):
                            record_admin_review_message("submission", sub_id, aid, sent_res["message_id"], admin_cap, is_caption=True)
                except Exception as exc:
                    logger.error("Failed to forward quest task %s to admin %s: %s", media_word, aid, exc)

        media_label = "video" if (is_video or is_video_note) else "photo"
        await client.send_text(
            chat_id,
            f"Verification {media_label} for [{item['category_name']}] received and sent to the admin for approval! You'll receive your points once approved.",
            reply_markup=menu_markup,
        )
        return

    if is_video or is_video_note:
        with get_db() as conn:
            menu_markup = build_main_menu_markup(conn, user_id)
        await client.send_text(
            chat_id,
            "Short videos can only be submitted for quest task verification (tap 📋 Tasks and select a task first). Please send a photo for clothing or general verification.",
            reply_markup=menu_markup,
        )
        return

    if upload_mode in ("verification", "clothing_selection_verification"):
        is_clothing_sel = upload_mode == "clothing_selection_verification"
        sub_type_val = "clothing_selection" if is_clothing_sel else "verification"
        local_filename = await client.download_file(file_id, UPLOADS_DIR)
        pts = settings.get("verification_points", 1)
        now = utc_now_iso()
        with get_db() as conn:
            cur = conn.execute(
                """
                INSERT INTO submissions (telegram_user_id, submission_type, local_filename, caption, points_awarded, pending_points, status, created_at)
                VALUES (?, ?, ?, ?, 0, ?, 'pending', ?)
                """,
                (user_id, sub_type_val, local_filename, caption, pts, now),
            )
            sub_id = cur.lastrowid
            if is_clothing_sel:
                conn.execute(
                    "UPDATE users SET pending_upload_mode = NULL, pending_clothing_selection_at = NULL, updated_at = ? WHERE telegram_user_id = ?",
                    (now, user_id),
                )
            else:
                conn.execute(
                    "UPDATE users SET pending_upload_mode = NULL, updated_at = ? WHERE telegram_user_id = ?",
                    (now, user_id),
                )
            menu_markup = build_main_menu_markup(conn, user_id)

        admin_ids = get_admin_chat_ids()
        if admin_ids:
            handle = f" (@{username})" if username else ""
            header_label = "Clothing selection verification" if is_clothing_sel else "Verification picture"
            admin_cap = (
                f"{header_label} from {full_name}{handle}\n"
                f"Pending approval (+{pts} pt{'s' if pts != 1 else ''}):"
            )
            if caption:
                admin_cap += f"\nCaption: {caption}"
            for aid in admin_ids:
                try:
                    sent_res = await client.send_photo_file(
                        aid,
                        UPLOADS_DIR / local_filename,
                        caption=admin_cap,
                        reply_markup=build_clothing_verify_markup(sub_id, pts),
                    )
                    if isinstance(sent_res, dict) and sent_res.get("message_id"):
                        record_admin_review_message("submission", sub_id, aid, sent_res["message_id"], admin_cap, is_caption=True)
                except Exception as exc:
                    logger.error("Failed to forward verification photo to admin %s: %s", aid, exc)

        confirm_label = "Clothing selection verification picture" if is_clothing_sel else "Verification picture"
        await client.send_text(
            chat_id,
            f"{confirm_label} received and sent to the admin for approval! You'll earn +{pts} pt{'s' if pts != 1 else ''} once approved.",
            reply_markup=menu_markup,
        )
        return

    # Upload clothing (ONLY allowed when admin has enabled clothing uploads for this user)
    with get_db() as conn:
        if not is_clothing_upload_enabled(conn, user_id):
            conn.execute(
                "UPDATE users SET pending_upload_mode = NULL, updated_at = ? WHERE telegram_user_id = ?",
                (utc_now_iso(), user_id),
            )
            menu_markup = build_main_menu_markup(conn, user_id)
            await client.send_text(
                chat_id,
                "📷 Clothing uploads are currently turned off, so this photo was NOT added to your wardrobe.\n\nIf this is a verification photo, tap 📸 Verify Clothing Selection or 📋 Tasks below first, then send your photo!",
                reply_markup=menu_markup,
            )
            return
        existing = conn.execute(
            "SELECT id FROM photos WHERE telegram_file_unique_id = ?", (file_unique_id,)
        ).fetchone()
        if existing:
            conn.execute(
                "UPDATE users SET pending_upload_mode = NULL, updated_at = ? WHERE telegram_user_id = ?",
                (utc_now_iso(), user_id),
            )
            await client.send_text(chat_id, "That clothing picture is already in your album!")
            return

    local_filename = await client.download_file(file_id, UPLOADS_DIR)
    now = utc_now_iso()

    with get_db() as conn:
        conn.execute(
            """
            INSERT INTO photos (
                telegram_file_id, telegram_file_unique_id, local_filename,
                uploaded_by, uploader_user_id, uploader_username, caption, uploaded_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (file_id, file_unique_id, local_filename, full_name, user_id, username, caption, now),
        )
        conn.execute(
            "UPDATE users SET pending_upload_mode = NULL, updated_at = ? WHERE telegram_user_id = ?",
            (now, user_id),
        )
        menu_markup = build_main_menu_markup(conn, user_id)

    await client.send_text(
        chat_id,
        "Clothing picture added to your album!",
        reply_markup=menu_markup,
    )


async def poll_telegram_loop(stop_event: asyncio.Event) -> None:
    if not tg_client.configured:
        logger.warning("TELEGRAM_BOT_TOKEN not set. Web UI is running, but Telegram bot polling is paused.")
        return

    offset = 0
    with get_db() as conn:
        row = conn.execute("SELECT value FROM bot_state WHERE key = 'update_offset'").fetchone()
        if row:
            offset = int(row["value"])

    logger.info("Telegram bot long-polling started.")
    while not stop_event.is_set():
        try:
            updates = await tg_client.call(
                "getUpdates",
                data={
                    "offset": offset,
                    "timeout": 25,
                    "allowed_updates": json.dumps(["message", "callback_query"]),
                },
                timeout=35.0,
            )
            for upd in updates:
                offset = max(offset, int(upd["update_id"]) + 1)
                try:
                    await handle_telegram_update(upd, tg_client)
                except Exception as exc:
                    logger.exception("Failed handling Telegram update %s: %s", upd.get("update_id"), exc)
            if updates:
                with get_db() as conn:
                    conn.execute(
                        "INSERT INTO bot_state(key, value) VALUES('update_offset', ?) "
                        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                        (str(offset),),
                    )
        except asyncio.CancelledError:
            break
        except Exception as exc:
            logger.error("Polling error (retrying in 3s): %s", exc)
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=3.0)
            except asyncio.TimeoutError:
                pass


async def send_quest_to_user(
    client: TelegramClient,
    user_row: sqlite3.Row,
    quest_date: str,
    force_reroll: bool = False,
) -> dict[str, Any]:
    uid = str(user_row["telegram_user_id"])
    chat_id = user_row["chat_id"]
    with get_db() as conn:
        quest, items, created = create_daily_quest_for_user(
            conn, uid, quest_date, force_reroll=force_reroll
        )
        if not quest or not items:
            return {"telegram_user_id": uid, "sent": False, "reason": "No active categories/tasks configured"}
        if not created and not force_reroll:
            return {"telegram_user_id": uid, "sent": False, "reason": "Already sent today"}
        settings = get_settings(conn)
        bonus = settings.get("quest_completion_bonus", 5)
        streak = int(user_row["quest_streak"]) if "quest_streak" in user_row.keys() else 0
        markup = build_main_menu_markup(conn, uid)

    lines = [f"🌅 Today's Quest ({quest_date})"]
    if streak > 0:
        lines.append(f"🔥 Current streak: {streak} day{'s' if streak != 1 else ''}")
    lines.append("")
    for idx, it in enumerate(items, start=1):
        lines.append(f"{idx}. [{it['category_name']}] {it['task_title']}")
    lines.append("")
    lines.append(
        f"Submit a verification photo for each task before 6:00 AM Eastern tomorrow to earn +{bonus} bonus points!"
    )
    if client.configured and chat_id:
        await client.send_text(chat_id, "\n".join(lines), reply_markup=markup)
        for it in items:
            afid = (it["audio_file_id"] or "").strip() if "audio_file_id" in it.keys() else ""
            afn = (it["audio_filename"] or "").strip() if "audio_filename" in it.keys() else ""
            aorig = (it["audio_original_name"] or afn or "Audio") if "audio_original_name" in it.keys() else (afn or "Audio")
            try:
                if afid:
                    await client.send_audio_id(
                        chat_id,
                        afid,
                        caption=f"🎧 [{it['category_name']}] {it['task_title']}",
                        title=Path(aorig).stem,
                    )
                elif afn and (AUDIO_DIR / afn).exists():
                    await client.send_audio_file(
                        chat_id,
                        AUDIO_DIR / afn,
                        caption=f"🎧 [{it['category_name']}] {it['task_title']}",
                        title=Path(aorig).stem,
                        filename=aorig,
                    )
            except Exception as exc:
                logger.error("Failed sending quest audio to user %s: %s", uid, exc)
        admin_ids = get_admin_chat_ids(exclude_chat_id=chat_id)
        if admin_ids:
            u_name = user_row["display_name"] if "display_name" in user_row.keys() else uid
            u_handle = f" (@{user_row['username']})" if ("username" in user_row.keys() and user_row["username"]) else ""
            admin_lines = [f"📋 Daily Quest sent to {u_name}{u_handle} ({quest_date}):"]
            for idx, it in enumerate(items, start=1):
                admin_lines.append(f"{idx}. [{it['category_name']}] {it['task_title']}")
            await notify_admins_text(client, "\n".join(admin_lines), exclude_chat_id=chat_id, log_label=f"daily quest for {uid}")
    return {"telegram_user_id": uid, "sent": True, "task_count": len(items), "quest_id": quest["id"]}


async def dispatch_due_daily_quests(
    client: TelegramClient, now_et: Optional[datetime] = None
) -> list[dict[str, Any]]:
    ref_utc = (now_et or now_eastern()).astimezone(timezone.utc)
    due_pairs: list[tuple[sqlite3.Row, str]] = []
    with get_db() as conn:
        settings = get_settings(conn)
        send_hour = settings.get("quest_send_hour_et", 6)
        users = conn.execute("SELECT * FROM users WHERE quests_enabled = 1").fetchall()
        for u in users:
            user_tz = u["timezone"] if ("timezone" in u.keys() and u["timezone"]) else DEFAULT_USER_TIMEZONE
            user_now = ref_utc.astimezone(get_user_tz(user_tz))
            if user_now.hour < send_hour:
                continue
            user_quest_date = user_now.strftime("%Y-%m-%d")
            exists = conn.execute(
                "SELECT 1 FROM daily_quests WHERE telegram_user_id = ? AND quest_date = ?",
                (str(u["telegram_user_id"]), user_quest_date),
            ).fetchone()
            if not exists:
                due_pairs.append((u, user_quest_date))

    results = []
    for u, user_quest_date in due_pairs:
        try:
            res = await send_quest_to_user(client, u, user_quest_date, force_reroll=False)
            results.append(res)
        except Exception as exc:
            logger.error("Failed sending daily quest to user %s: %s", u["telegram_user_id"], exc)
    return results


async def dispatch_due_nudges(
    client: TelegramClient, now_et: Optional[datetime] = None
) -> list[str]:
    ref_utc = (now_et or now_eastern()).astimezone(timezone.utc)
    with get_db() as conn:
        settings = get_settings(conn)
        if not settings.get("nudge_enabled", 1):
            return []
        nudge_hour = settings.get("nudge_hour_et", 18)
        nudge_text = get_text_setting(conn, "nudge_message").strip()
        candidate_quests = conn.execute(
            """
            SELECT dq.id, dq.telegram_user_id, dq.quest_date, u.chat_id, u.timezone
            FROM daily_quests dq
            JOIN users u ON u.telegram_user_id = dq.telegram_user_id
            WHERE dq.nudge_sent = 0 AND u.quests_enabled = 1
            """
        ).fetchall()
        quests = []
        for q in candidate_quests:
            user_tz = q["timezone"] if ("timezone" in q.keys() and q["timezone"]) else DEFAULT_USER_TIMEZONE
            user_now = ref_utc.astimezone(get_user_tz(user_tz))
            if user_now.hour >= nudge_hour and q["quest_date"] == user_now.strftime("%Y-%m-%d"):
                quests.append(q)

        to_send = []
        for q in quests:
            pending_count = conn.execute(
                "SELECT COUNT(*) FROM daily_quest_items WHERE quest_id = ? AND status = 'pending'",
                (q["id"],),
            ).fetchone()[0]
            conn.execute("UPDATE daily_quests SET nudge_sent = 1 WHERE id = ?", (q["id"],))
            if pending_count > 0 and nudge_text:
                msg = nudge_text.replace("{remaining}", str(pending_count))
                markup = build_main_menu_markup(conn, str(q["telegram_user_id"]))
                to_send.append((str(q["telegram_user_id"]), q["chat_id"], msg, markup))

    sent_users = []
    for uid, chat_id, msg, markup in to_send:
        if client.configured and chat_id:
            try:
                await client.send_text(chat_id, msg, reply_markup=markup)
                sent_users.append(uid)
            except Exception as exc:
                logger.error("Failed sending nudge to user %s: %s", uid, exc)
    return sent_users


async def quest_scheduler_loop(stop_event: asyncio.Event) -> None:
    logger.info("Quest & nudge scheduler started (America/New_York).")
    while not stop_event.is_set():
        try:
            with get_db() as conn:
                expire_overdue_quests(conn)
            await dispatch_due_daily_quests(tg_client)
            await dispatch_due_nudges(tg_client)
        except asyncio.CancelledError:
            break
        except Exception as exc:
            logger.error("Quest scheduler error: %s", exc)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=30.0)
        except asyncio.TimeoutError:
            pass


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    stop_event = asyncio.Event()
    poll_task = None
    quest_task = None
    if not DISABLE_POLLING:
        poll_task = asyncio.create_task(poll_telegram_loop(stop_event))
        quest_task = asyncio.create_task(quest_scheduler_loop(stop_event))
    try:
        yield
    finally:
        stop_event.set()
        for t in (poll_task, quest_task):
            if t:
                t.cancel()
                try:
                    await t
                except asyncio.CancelledError:
                    pass


init_db()
app = FastAPI(title="Telegram Photo Picker & Rewards", lifespan=lifespan)
STATIC_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

def _expected_session_token() -> str:
    return hmac.new(_SESSION_SECRET.encode(), b"tpp_authenticated", hashlib.sha256).hexdigest()


def is_request_authenticated(request: Request) -> bool:
    if not WEB_PASSWORD:
        return True
    token = request.cookies.get(SESSION_COOKIE_NAME, "")
    return bool(token) and hmac.compare_digest(token, _expected_session_token())


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    path = request.url.path
    public_paths = {"/", "/healthz", "/api/auth/status", "/api/auth/login", "/api/auth/logout"}
    if WEB_PASSWORD and path not in public_paths and not path.startswith("/static/"):
        if not is_request_authenticated(request):
            return JSONResponse(status_code=401, content={"detail": "Authentication required"})
    return await call_next(request)


class LoginRequest(BaseModel):
    password: str


@app.get("/healthz")
def healthz():
    return {"status": "ok"}


@app.get("/api/auth/status")
def api_auth_status(request: Request):
    return {
        "password_enabled": bool(WEB_PASSWORD),
        "authenticated": is_request_authenticated(request),
    }


@app.post("/api/auth/login")
def api_auth_login(req: LoginRequest, request: Request):
    if not WEB_PASSWORD:
        return {"authenticated": True}
    if not hmac.compare_digest(req.password, WEB_PASSWORD):
        raise HTTPException(status_code=401, detail="Incorrect password")
    resp = JSONResponse({"authenticated": True})
    is_https = request.headers.get("x-forwarded-proto", request.url.scheme) == "https"
    resp.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=_expected_session_token(),
        httponly=True,
        samesite="lax",
        secure=is_https,
        max_age=60 * 60 * 24 * 30,
    )
    return resp


@app.post("/api/auth/logout")
def api_auth_logout():
    resp = JSONResponse({"authenticated": False})
    resp.delete_cookie(key=SESSION_COOKIE_NAME)
    return resp



class SendRequest(BaseModel):
    photo_ids: list[int]
    recipient_user_id: Optional[str] = None
    caption: str = ""
    send_as_album: bool = True


class RewardCreate(BaseModel):
    title: str
    description: str = ""
    cost: int = 10
    rarity: Literal["basic", "uncommon", "rare"] = "basic"
    includes_lockbox_code: bool = False
    grants_streak_freeze: bool = False


class UserClothingUploadToggleRequest(BaseModel):
    enabled: bool


class SubmissionRejectRequest(BaseModel):
    reason: str = ""


class SettingsUpdate(BaseModel):
    clothing_points: int
    verification_points: int
    reroll_cost: int
    reward_cost_increment: int = 5
    weight_basic: int = 65
    weight_uncommon: int = 25
    weight_rare: int = 10
    gamble_cost: int = 5
    gamble_base_chance: int = 70
    gamble_chance_decay: int = 15
    gamble_min_chance: int = 10


class RewardCostUpdate(BaseModel):
    cost: int
    reset_base: bool = False


class RewardRarityUpdate(BaseModel):
    rarity: Literal["basic", "uncommon", "rare"]


class PointsAdjustRequest(BaseModel):
    delta: int
    reason: str = "Manual adjustment"
    notify_user: bool = False


class UserPointsLabelUpdate(BaseModel):
    points_label: str = ""


@app.get("/")
def serve_index():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/uploads/{filename}")
def serve_upload(filename: str):
    safe_name = Path(filename).name
    target = UPLOADS_DIR / safe_name
    if not target.is_file():
        raise HTTPException(status_code=404, detail="Photo file not found")
    return FileResponse(target)


@app.get("/api/status")
def api_status():
    today = today_local_str()
    with get_db() as conn:
        total_photos = conn.execute("SELECT COUNT(*) FROM photos").fetchone()[0]
        today_count = conn.execute(
            "SELECT COUNT(*) FROM selections WHERE selected_date = ?", (today,)
        ).fetchone()[0]
        pending_redemptions = conn.execute(
            "SELECT COUNT(*) FROM reward_redemptions WHERE fulfilled = 0"
        ).fetchone()[0]
    return {
        "bot_configured": bool(tg_client.token),
        "target_configured": bool(TARGET_CHAT_ID),
        "admin_configured": bool(get_admin_chat_ids()),
        "password_enabled": bool(WEB_PASSWORD),
        "target_chat_id": TARGET_CHAT_ID if TARGET_CHAT_ID else None,
        "total_photos": total_photos,
        "today_count": today_count,
        "pending_redemptions": pending_redemptions,
        "today_date": today,
    }


@app.get("/api/photos")
def api_list_photos(
    sort: Literal["least_recent", "newest", "most_used"] = Query("least_recent"),
    filter_by: Literal["all", "never_sent", "sent_today"] = Query("all", alias="filter"),
    user_id: Optional[str] = Query(None),
):
    today = today_local_str()
    order_clause = {
        "least_recent": "CASE WHEN p.last_selected_at IS NULL THEN 0 ELSE 1 END ASC, p.last_selected_at ASC, p.uploaded_at DESC",
        "newest": "p.uploaded_at DESC",
        "most_used": "p.times_selected DESC, p.uploaded_at DESC",
    }[sort]

    conditions: list[str] = []
    params: list[Any] = [today]
    if user_id:
        conditions.append("p.uploader_user_id = ?")
        params.append(user_id)
    if filter_by == "never_sent":
        conditions.append("p.last_selected_at IS NULL")
    elif filter_by == "sent_today":
        conditions.append("EXISTS (SELECT 1 FROM selections s2 WHERE s2.photo_id = p.id AND s2.selected_date = ?)")
        params.append(today)

    where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""

    query = f"""
        SELECT
            p.id,
            p.local_filename,
            p.uploaded_by,
            p.uploader_user_id,
            p.uploader_username,
            p.caption,
            p.uploaded_at,
            p.last_selected_at,
            p.times_selected,
            (SELECT COUNT(*) FROM selections s WHERE s.photo_id = p.id AND s.selected_date = ?) AS sent_today_count
        FROM photos p
        {where_clause}
        ORDER BY {order_clause}
    """
    with get_db() as conn:
        rows = conn.execute(query, params).fetchall()

    return [
        {
            "id": r["id"],
            "url": f"/uploads/{r['local_filename']}" if r["local_filename"] else "",
            "uploaded_by": r["uploaded_by"],
            "uploader_user_id": r["uploader_user_id"],
            "uploader_username": r["uploader_username"],
            "caption": r["caption"],
            "uploaded_at": r["uploaded_at"],
            "last_selected_at": r["last_selected_at"],
            "times_selected": r["times_selected"],
            "sent_today_count": r["sent_today_count"],
        }
        for r in rows
    ]


@app.post("/api/photos/upload")
async def api_local_upload(
    file: UploadFile = File(...),
    user_id: Optional[str] = Form(None),
):
    if not file.content_type or not file.content_type.startswith("image/"):
        raise HTTPException(status_code=400, detail="Only image files are supported.")
    ext = Path(file.filename or "image.jpg").suffix.lower() or ".jpg"
    local_name = f"{uuid.uuid4().hex}{ext}"
    UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
    dest = UPLOADS_DIR / local_name
    content = await file.read()
    dest.write_bytes(content)

    uploaded_by = "Web Upload"
    uploader_uid = ""
    uploader_uname = ""
    with get_db() as conn:
        if user_id:
            u = conn.execute(
                "SELECT telegram_user_id, display_name, username FROM users WHERE telegram_user_id = ?",
                (user_id,),
            ).fetchone()
            if u:
                uploaded_by = u["display_name"]
                uploader_uid = u["telegram_user_id"]
                uploader_uname = u["username"]
        cur = conn.execute(
            """
            INSERT INTO photos (local_filename, uploaded_by, uploader_user_id, uploader_username, caption, uploaded_at)
            VALUES (?, ?, ?, ?, '', ?)
            """,
            (local_name, uploaded_by, uploader_uid, uploader_uname, utc_now_iso()),
        )
        photo_id = cur.lastrowid

    return {"id": photo_id, "url": f"/uploads/{local_name}"}


@app.post("/api/send")
async def api_send_photos(req: SendRequest):
    if not tg_client.configured:
        raise HTTPException(status_code=400, detail="TELEGRAM_BOT_TOKEN is not set.")
    if not req.photo_ids:
        raise HTTPException(status_code=400, detail="Select at least one photo to send.")

    unique_ids = list(dict.fromkeys(req.photo_ids))
    placeholders = ",".join("?" for _ in unique_ids)

    with get_db() as conn:
        rows = conn.execute(
            f"SELECT id, local_filename, uploader_user_id FROM photos WHERE id IN ({placeholders})",
            unique_ids,
        ).fetchall()

        recipient_name = "Default Target"
        if req.recipient_user_id:
            u = conn.execute(
                "SELECT chat_id, display_name FROM users WHERE telegram_user_id = ?",
                (req.recipient_user_id,),
            ).fetchone()
            if not u:
                raise HTTPException(status_code=404, detail="Selected recipient user not found.")
            dest_chat_id = str(u["chat_id"])
            recipient_name = u["display_name"]
        else:
            if not TARGET_CHAT_ID:
                raise HTTPException(status_code=400, detail="Select a user first (or configure TARGET_CHAT_ID).")
            dest_chat_id = TARGET_CHAT_ID

    row_map = {r["id"]: r for r in rows}
    missing = [pid for pid in unique_ids if pid not in row_map]
    if missing:
        raise HTTPException(status_code=404, detail=f"Photos not found: {missing}")

    if req.recipient_user_id:
        wrong_owner = [
            pid for pid in unique_ids
            if row_map[pid]["uploader_user_id"] and row_map[pid]["uploader_user_id"] != req.recipient_user_id
        ]
        if wrong_owner:
            raise HTTPException(
                status_code=400,
                detail="You can only send a user's own uploaded photos to that user.",
            )

    file_paths = []
    for pid in unique_ids:
        p = UPLOADS_DIR / row_map[pid]["local_filename"]
        if not p.is_file():
            raise HTTPException(status_code=404, detail=f"File missing on disk for photo {pid}")
        file_paths.append(p)

    try:
        if req.send_as_album and len(file_paths) > 1:
            for i in range(0, len(file_paths), 10):
                batch = file_paths[i : i + 10]
                batch_caption = req.caption if i == 0 else ""
                if len(batch) == 1:
                    await tg_client.send_photo_file(dest_chat_id, batch[0], caption=batch_caption)
                else:
                    await tg_client.send_media_group_files(dest_chat_id, batch, caption=batch_caption)
        else:
            for idx, path in enumerate(file_paths):
                cap = req.caption if idx == 0 else ""
                await tg_client.send_photo_file(dest_chat_id, path, caption=cap)
    except Exception as exc:
        logger.exception("Failed to send via Telegram: %s", exc)
        raise HTTPException(status_code=502, detail=f"Telegram send failed: {exc}")

    now_iso = utc_now_iso()
    today = today_local_str()
    with get_db() as conn:
        for pid in unique_ids:
            conn.execute(
                """
                UPDATE photos
                SET last_selected_at = ?, times_selected = times_selected + 1
                WHERE id = ?
                """,
                (now_iso, pid),
            )
            conn.execute(
                """
                INSERT INTO selections (photo_id, selected_at, selected_date, caption_sent, recipient_chat_id)
                VALUES (?, ?, ?, ?, ?)
                """,
                (pid, now_iso, today, req.caption, dest_chat_id),
            )
        if req.recipient_user_id:
            conn.execute(
                "UPDATE users SET pending_clothing_selection_at = ?, updated_at = ? WHERE telegram_user_id = ?",
                (now_iso, now_iso, req.recipient_user_id),
            )
        else:
            conn.execute(
                "UPDATE users SET pending_clothing_selection_at = ?, updated_at = ? WHERE chat_id = ?",
                (now_iso, now_iso, dest_chat_id),
            )

    try:
        await tg_client.send_text(
            dest_chat_id,
            "👗 Your clothing selection is ready! When you're dressed, tap the button below to upload your verification picture (please don't use Upload clothing).",
            reply_markup={
                "inline_keyboard": [
                    [{"text": "📸 Verify Clothing Selection", "callback_data": "action:upload_clothing_selection_verify"}],
                ]
            },
        )
    except Exception as exc:
        logger.warning("Failed to send clothing selection verify prompt to %s: %s", dest_chat_id, exc)

    return {"sent_count": len(unique_ids), "recipient": recipient_name, "selected_at": now_iso}


@app.delete("/api/photos/{photo_id}")
def api_delete_photo(photo_id: int):
    with get_db() as conn:
        row = conn.execute("SELECT local_filename FROM photos WHERE id = ?", (photo_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Photo not found")
        conn.execute("DELETE FROM photos WHERE id = ?", (photo_id,))
    file_path = UPLOADS_DIR / row["local_filename"]
    if file_path.is_file():
        file_path.unlink()
    return {"deleted": photo_id}


@app.get("/api/history")
def api_history(limit: int = Query(50, ge=1, le=200)):
    with get_db() as conn:
        rows = conn.execute(
            """
            SELECT
                s.id,
                s.photo_id,
                s.selected_at,
                s.selected_date,
                s.caption_sent,
                s.recipient_chat_id,
                p.local_filename,
                p.uploaded_by,
                COALESCE((SELECT u.display_name FROM users u WHERE u.chat_id = s.recipient_chat_id LIMIT 1), s.recipient_chat_id) AS recipient_name
            FROM selections s
            JOIN photos p ON p.id = s.photo_id
            ORDER BY s.selected_at DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
    return [
        {
            "id": r["id"],
            "photo_id": r["photo_id"],
            "selected_at": r["selected_at"],
            "selected_date": r["selected_date"],
            "caption_sent": r["caption_sent"],
            "url": f"/uploads/{r['local_filename']}" if r["local_filename"] else "",
            "uploaded_by": r["uploaded_by"],
            "recipient_name": r["recipient_name"],
        }
        for r in rows
    ]


# --- Points, Rewards & Submissions Management API ---


@app.get("/api/settings")
def api_get_settings():
    with get_db() as conn:
        return get_settings(conn)


@app.put("/api/settings")
def api_update_settings(req: SettingsUpdate):
    if (
        req.clothing_points < 0
        or req.verification_points < 0
        or req.reroll_cost < 0
        or req.reward_cost_increment < 0
        or req.weight_basic < 1
        or req.weight_uncommon < 1
        or req.weight_rare < 1
        or req.gamble_cost < 0
        or not (1 <= req.gamble_base_chance <= 100)
        or not (0 <= req.gamble_chance_decay <= 100)
        or not (1 <= req.gamble_min_chance <= 100)
    ):
        raise HTTPException(status_code=400, detail="Invalid point, weight, or gamble percentage values.")
    with get_db() as conn:
        for key, val in [
            ("clothing_points", req.clothing_points),
            ("verification_points", req.verification_points),
            ("reroll_cost", req.reroll_cost),
            ("reward_cost_increment", req.reward_cost_increment),
            ("weight_basic", req.weight_basic),
            ("weight_uncommon", req.weight_uncommon),
            ("weight_rare", req.weight_rare),
            ("gamble_cost", req.gamble_cost),
            ("gamble_base_chance", req.gamble_base_chance),
            ("gamble_chance_decay", req.gamble_chance_decay),
            ("gamble_min_chance", req.gamble_min_chance),
        ]:
            conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, str(val)),
            )
        return get_settings(conn)


@app.get("/api/rewards")
def api_list_rewards(user_id: Optional[str] = Query(None)):
    with get_db() as conn:
        rows = conn.execute("SELECT * FROM rewards ORDER BY active DESC, id ASC").fetchall()
        if not user_id:
            return [dict(r) for r in rows]
        result = []
        for r in rows:
            item = dict(r)
            u_cost, u_base, u_times = get_user_reward_pricing(conn, user_id, r)
            item["cost"] = u_cost
            item["base_cost"] = u_base
            item["times_redeemed"] = u_times
            result.append(item)
        return result


@app.post("/api/rewards")
def api_create_reward(req: RewardCreate):
    title = req.title.strip()
    if not title:
        raise HTTPException(status_code=400, detail="Reward title is required.")
    if req.cost < 0:
        raise HTTPException(status_code=400, detail="Cost must be 0 or greater.")
    with get_db() as conn:
        cur = conn.execute(
            "INSERT INTO rewards (title, description, cost, base_cost, times_redeemed, rarity, includes_lockbox_code, grants_streak_freeze, active, created_at) VALUES (?, ?, ?, ?, 0, ?, ?, ?, 1, ?)",
            (title, req.description.strip(), req.cost, req.cost, normalize_rarity(req.rarity), 1 if req.includes_lockbox_code else 0, 1 if req.grants_streak_freeze else 0, utc_now_iso()),
        )
        row = conn.execute("SELECT * FROM rewards WHERE id = ?", (cur.lastrowid,)).fetchone()
    return dict(row)


@app.patch("/api/rewards/{reward_id}/cost")
def api_update_reward_cost(reward_id: int, req: RewardCostUpdate):
    if req.cost < 0:
        raise HTTPException(status_code=400, detail="Cost must be 0 or greater.")
    with get_db() as conn:
        row = conn.execute("SELECT id FROM rewards WHERE id = ?", (reward_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Reward not found")
        if req.reset_base:
            conn.execute("UPDATE rewards SET cost = ?, base_cost = ? WHERE id = ?", (req.cost, req.cost, reward_id))
        else:
            conn.execute("UPDATE rewards SET cost = ? WHERE id = ?", (req.cost, reward_id))
        updated = conn.execute("SELECT * FROM rewards WHERE id = ?", (reward_id,)).fetchone()
    return dict(updated)


@app.patch("/api/rewards/{reward_id}/rarity")
def api_update_reward_rarity(reward_id: int, req: RewardRarityUpdate):
    with get_db() as conn:
        row = conn.execute("SELECT id FROM rewards WHERE id = ?", (reward_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Reward not found")
        conn.execute("UPDATE rewards SET rarity = ? WHERE id = ?", (normalize_rarity(req.rarity), reward_id))
        updated = conn.execute("SELECT * FROM rewards WHERE id = ?", (reward_id,)).fetchone()
    return dict(updated)


@app.post("/api/rewards/{reward_id}/reset-cost")
def api_reset_reward_cost(reward_id: int):
    with get_db() as conn:
        row = conn.execute("SELECT base_cost FROM rewards WHERE id = ?", (reward_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Reward not found")
        conn.execute("UPDATE rewards SET cost = base_cost WHERE id = ?", (reward_id,))
        updated = conn.execute("SELECT * FROM rewards WHERE id = ?", (reward_id,)).fetchone()
    return dict(updated)


@app.patch("/api/rewards/{reward_id}/toggle")
def api_toggle_reward(reward_id: int):
    with get_db() as conn:
        row = conn.execute("SELECT active FROM rewards WHERE id = ?", (reward_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Reward not found")
        new_active = 0 if row["active"] else 1
        conn.execute("UPDATE rewards SET active = ? WHERE id = ?", (new_active, reward_id))
        updated = conn.execute("SELECT * FROM rewards WHERE id = ?", (reward_id,)).fetchone()
    return dict(updated)




class RewardEdit(BaseModel):
    title: str
    description: str = ""


@app.patch("/api/rewards/{reward_id}")
def api_edit_reward(reward_id: int, req: RewardEdit):
    title = req.title.strip()
    if not title:
        raise HTTPException(status_code=400, detail="Reward title is required.")
    with get_db() as conn:
        row = conn.execute("SELECT id FROM rewards WHERE id = ?", (reward_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Reward not found")
        conn.execute(
            "UPDATE rewards SET title = ?, description = ? WHERE id = ?",
            (title, req.description.strip(), reward_id),
        )
        updated = conn.execute("SELECT * FROM rewards WHERE id = ?", (reward_id,)).fetchone()
    return dict(updated)


@app.patch("/api/users/{telegram_user_id}/rewards/{reward_id}/cost")
def api_set_user_reward_cost(telegram_user_id: str, reward_id: int, req: RewardCostUpdate):
    if req.cost < 0:
        raise HTTPException(status_code=400, detail="Cost must be 0 or greater.")
    with get_db() as conn:
        reward = conn.execute("SELECT * FROM rewards WHERE id = ?", (reward_id,)).fetchone()
        if not reward:
            raise HTTPException(status_code=404, detail="Reward not found")
        existing = conn.execute(
            "SELECT base_cost, times_redeemed FROM user_reward_prices WHERE telegram_user_id = ? AND reward_id = ?",
            (telegram_user_id, reward_id),
        ).fetchone()
        if existing:
            new_base = req.cost if req.reset_base else int(existing["base_cost"])
            conn.execute(
                "UPDATE user_reward_prices SET cost = ?, base_cost = ? WHERE telegram_user_id = ? AND reward_id = ?",
                (req.cost, new_base, telegram_user_id, reward_id),
            )
        else:
            conn.execute(
                "INSERT INTO user_reward_prices (telegram_user_id, reward_id, cost, base_cost, times_redeemed) VALUES (?, ?, ?, ?, 0)",
                (telegram_user_id, reward_id, req.cost, req.cost),
            )
        u_cost, u_base, u_times = get_user_reward_pricing(conn, telegram_user_id, reward)
    return {"telegram_user_id": telegram_user_id, "reward_id": reward_id, "cost": u_cost, "base_cost": u_base, "times_redeemed": u_times}


@app.post("/api/users/{telegram_user_id}/rewards/{reward_id}/reset-cost")
def api_reset_user_reward_cost(telegram_user_id: str, reward_id: int):
    with get_db() as conn:
        reward = conn.execute("SELECT * FROM rewards WHERE id = ?", (reward_id,)).fetchone()
        if not reward:
            raise HTTPException(status_code=404, detail="Reward not found")
        existing = conn.execute(
            "SELECT base_cost FROM user_reward_prices WHERE telegram_user_id = ? AND reward_id = ?",
            (telegram_user_id, reward_id),
        ).fetchone()
        if existing:
            conn.execute(
                "UPDATE user_reward_prices SET cost = base_cost WHERE telegram_user_id = ? AND reward_id = ?",
                (telegram_user_id, reward_id),
            )
        u_cost, u_base, u_times = get_user_reward_pricing(conn, telegram_user_id, reward)
    return {"telegram_user_id": telegram_user_id, "reward_id": reward_id, "cost": u_cost, "base_cost": u_base, "times_redeemed": u_times}


@app.delete("/api/rewards/{reward_id}")
def api_delete_reward(reward_id: int):
    with get_db() as conn:
        row = conn.execute("SELECT id FROM rewards WHERE id = ?", (reward_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Reward not found")
        conn.execute("DELETE FROM rewards WHERE id = ?", (reward_id,))
    return {"deleted": reward_id}


@app.get("/api/users")
def api_list_users():
    today = today_local_str()
    with get_db() as conn:
        users = conn.execute(
            """
            SELECT
                u.*,
                (SELECT COUNT(*) FROM photos p WHERE p.uploader_user_id = u.telegram_user_id) AS photo_count,
                (SELECT COUNT(*) FROM selections s WHERE s.recipient_chat_id = u.chat_id AND s.selected_date = ?) AS sent_today_count
            FROM users u
            ORDER BY u.display_name COLLATE NOCASE ASC
            """,
            (today,),
        ).fetchall()
        rewards_map = {
            int(r["id"]): r["title"]
            for r in conn.execute("SELECT id, title FROM rewards").fetchall()
        }
        excluded_cats_by_user: dict[str, list[int]] = {}
        for xrow in conn.execute(
            "SELECT telegram_user_id, category_id FROM user_excluded_quest_categories ORDER BY category_id ASC"
        ).fetchall():
            excluded_cats_by_user.setdefault(xrow["telegram_user_id"], []).append(int(xrow["category_id"]))
    result = []
    for u in users:
        choice_titles = []
        if u["current_reward_choices"]:
            try:
                ids = json.loads(u["current_reward_choices"])
                choice_titles = [rewards_map[int(i)] for i in ids if int(i) in rewards_map]
            except (ValueError, TypeError):
                choice_titles = []
        active_q, active_items = get_active_quest_items(conn, u["telegram_user_id"])
        result.append(
            {
                "telegram_user_id": u["telegram_user_id"],
                "chat_id": u["chat_id"],
                "display_name": u["display_name"],
                "username": u["username"],
                "points": u["points"],
                "points_label": (u["points_label"] or "").strip() if "points_label" in u.keys() else "",
                "photo_count": u["photo_count"],
                "sent_today_count": u["sent_today_count"],
                "current_choices": choice_titles,
                "is_admin": bool(u["is_admin"]) if "is_admin" in u.keys() else False,
                "is_env_admin": (str(u["chat_id"] or "") in parse_env_admin_ids() or str(u["telegram_user_id"] or "") in parse_env_admin_ids()),
                "quests_enabled": bool(u["quests_enabled"]),
                "excluded_quest_category_ids": excluded_cats_by_user.get(u["telegram_user_id"], []),
                "quest_streak": int(u["quest_streak"]),
                "streak_freezes": int(u["streak_freezes"]) if ("streak_freezes" in u.keys() and u["streak_freezes"]) else 0,
                "clothing_upload_enabled": bool(u["clothing_upload_enabled"]) if "clothing_upload_enabled" in u.keys() else False,
                "timezone": (u["timezone"] if ("timezone" in u.keys() and u["timezone"]) else DEFAULT_USER_TIMEZONE),
                "best_quest_streak": int(u["best_quest_streak"]),
                "last_completed_quest_date": u["last_completed_quest_date"],
                "lockbox_device_id": u["lockbox_device_id"] or "",
                "lockbox_client_id": u["lockbox_client_id"] or "",
                "has_custom_lockbox_credentials": bool((u["lockbox_client_id"] or "").strip() and (u["lockbox_client_secret"] or "").strip()),
                "active_quest_date": active_q["quest_date"] if active_q else None,
                "active_quest_items": [
                    {
                        "id": it["id"],
                        "category_name": it["category_name"],
                        "task_title": it["task_title"],
                        "status": it["status"],
                        "is_bonus": bool(it["is_bonus"]),
                        "is_custom": bool(it["is_custom"]),
                        "points_awarded": int(it["points_awarded"] or 0),
                    }
                    for it in active_items
                ],
                "updated_at": u["updated_at"],
            }
        )
    return result


@app.post("/api/users/{telegram_user_id}/points")
async def api_adjust_user_points(telegram_user_id: str, req: PointsAdjustRequest):
    if req.notify_user:
        res = await grant_points_with_notification(
            telegram_user_id, req.delta, req.reason.strip() or "Manual adjustment", client=tg_client
        )
        return {"telegram_user_id": telegram_user_id, "points": res["points"], "notified": True}
    with get_db() as conn:
        row = conn.execute(
            "SELECT telegram_user_id FROM users WHERE telegram_user_id = ?", (telegram_user_id,)
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="User not found")
        new_balance = adjust_user_points(conn, telegram_user_id, req.delta, req.reason.strip() or "Manual adjustment")
    return {"telegram_user_id": telegram_user_id, "points": new_balance, "notified": False}


class UserTimezoneUpdateRequest(BaseModel):
    timezone: str


@app.put("/api/users/{telegram_user_id}/timezone")
def api_update_user_timezone(telegram_user_id: str, req: UserTimezoneUpdateRequest):
    tz_name = (req.timezone or "").strip() or DEFAULT_USER_TIMEZONE
    try:
        ZoneInfo(tz_name)
    except Exception:
        raise HTTPException(status_code=400, detail=f"Invalid IANA timezone: {tz_name}")
    with get_db() as conn:
        row = conn.execute(
            "SELECT telegram_user_id, display_name FROM users WHERE telegram_user_id = ?",
            (telegram_user_id,),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="User not found")
        conn.execute(
            "UPDATE users SET timezone = ?, updated_at = ? WHERE telegram_user_id = ?",
            (tz_name, utc_now_iso(), telegram_user_id),
        )
    return {"ok": True, "telegram_user_id": telegram_user_id, "timezone": tz_name}


@app.put("/api/users/{telegram_user_id}/clothing-upload")
def api_toggle_user_clothing_upload(telegram_user_id: str, req: UserClothingUploadToggleRequest):
    with get_db() as conn:
        row = conn.execute(
            "SELECT telegram_user_id, display_name FROM users WHERE telegram_user_id = ?", (telegram_user_id,)
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="User not found")
        conn.execute(
            "UPDATE users SET clothing_upload_enabled = ?, updated_at = ? WHERE telegram_user_id = ?",
            (1 if req.enabled else 0, utc_now_iso(), telegram_user_id),
        )
    return {
        "telegram_user_id": telegram_user_id,
        "display_name": row["display_name"],
        "clothing_upload_enabled": bool(req.enabled),
    }


@app.patch("/api/users/{telegram_user_id}/points-label")
def api_set_user_points_label(telegram_user_id: str, req: UserPointsLabelUpdate):
    label = (req.points_label or "").strip()[:40]
    with get_db() as conn:
        row = conn.execute(
            "SELECT telegram_user_id, display_name FROM users WHERE telegram_user_id = ?", (telegram_user_id,)
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="User not found")
        conn.execute(
            "UPDATE users SET points_label = ?, updated_at = ? WHERE telegram_user_id = ?",
            (label, utc_now_iso(), telegram_user_id),
        )
    return {
        "telegram_user_id": telegram_user_id,
        "display_name": row["display_name"],
        "points_label": label or "Points",
    }


@app.get("/api/redemptions")
def api_list_redemptions(limit: int = Query(50, ge=1, le=200)):
    with get_db() as conn:
        rows = conn.execute(
            """
            SELECT
                rr.id,
                rr.telegram_user_id,
                rr.reward_title,
                rr.cost,
                rr.redeemed_at,
                rr.fulfilled,
                COALESCE(u.display_name, rr.telegram_user_id) AS display_name,
                COALESCE(u.username, '') AS username
            FROM reward_redemptions rr
            LEFT JOIN users u ON u.telegram_user_id = rr.telegram_user_id
            ORDER BY rr.id DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
    return [dict(r) for r in rows]


@app.patch("/api/redemptions/{redemption_id}/fulfill")
def api_toggle_redemption(redemption_id: int):
    with get_db() as conn:
        row = conn.execute(
            "SELECT fulfilled FROM reward_redemptions WHERE id = ?", (redemption_id,)
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Redemption not found")
        new_val = 0 if row["fulfilled"] else 1
        conn.execute(
            "UPDATE reward_redemptions SET fulfilled = ? WHERE id = ?",
            (new_val, redemption_id),
        )
    return {"id": redemption_id, "fulfilled": new_val}


@app.get("/api/submissions")
def api_list_submissions(limit: int = Query(40, ge=1, le=200)):
    with get_db() as conn:
        rows = conn.execute(
            """
            SELECT
                s.id,
                s.submission_type,
                s.local_filename,
                s.caption,
                s.points_awarded,
                s.pending_points,
                s.status,
                s.category_name,
                s.task_title,
                s.created_at,
                COALESCE(u.display_name, s.telegram_user_id) AS display_name
            FROM submissions s
            LEFT JOIN users u ON u.telegram_user_id = s.telegram_user_id
            ORDER BY CASE WHEN s.status = 'pending' THEN 0 ELSE 1 END ASC, s.id DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
    return [
        {
            "id": r["id"],
            "submission_type": r["submission_type"],
            "url": f"/uploads/{r['local_filename']}" if r["local_filename"] else "",
            "caption": r["caption"],
            "points_awarded": r["points_awarded"],
            "pending_points": r["pending_points"],
            "status": r["status"],
            "category_name": r["category_name"] or "",
            "task_title": r["task_title"] or "",
            "created_at": r["created_at"],
            "display_name": r["display_name"],
        }
        for r in rows
    ]


class SubmissionApproveRequest(BaseModel):
    points: Optional[int] = None


@app.post("/api/submissions/{submission_id}/approve")
async def api_approve_submission(
    submission_id: int,
    payload: Optional[SubmissionApproveRequest] = None,
):
    pts_override = payload.points if payload is not None else None
    if pts_override is not None and (pts_override < 0 or pts_override > 1000):
        raise HTTPException(status_code=400, detail="Points must be between 0 and 1000")
    return await review_submission(
        submission_id, approve=True, client=tg_client, points_override=pts_override, reviewer_name="Dashboard Admin"
    )


@app.post("/api/submissions/{submission_id}/reject")
async def api_reject_submission(
    submission_id: int,
    payload: Optional[SubmissionRejectRequest] = None,
):
    reason = payload.reason.strip() if payload else ""
    return await review_submission(
        submission_id, approve=False, client=tg_client, rejection_reason=reason, reviewer_name="Dashboard Admin"
    )


@app.get("/api/backup/db")
def api_backup_db():
    if not DB_PATH.is_file():
        raise HTTPException(status_code=404, detail="Database file not found")
    stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
    filename = f"photos_backup_{stamp}.db"
    tmp_fd, tmp_path = tempfile.mkstemp(suffix=".db")
    os.close(tmp_fd)
    try:
        with get_db() as src_conn:
            dst_conn = sqlite3.connect(tmp_path)
            try:
                src_conn.backup(dst_conn)
            finally:
                dst_conn.close()
        data = Path(tmp_path).read_bytes()
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
    return Response(
        content=data,
        media_type="application/x-sqlite3",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


class PraiseCreate(BaseModel):
    phrases: str


@app.get("/api/praise")
def api_list_praise():
    with get_db() as conn:
        rows = conn.execute("SELECT id, phrase, created_at FROM praise_phrases ORDER BY id DESC").fetchall()
    return [dict(r) for r in rows]


@app.post("/api/praise")
def api_add_praise(req: PraiseCreate):
    lines = [line.strip() for line in req.phrases.splitlines() if line.strip()]
    if not lines:
        raise HTTPException(status_code=400, detail="Enter at least one phrase.")
    now = utc_now_iso()
    created = []
    with get_db() as conn:
        for line in lines:
            cur = conn.execute(
                "INSERT INTO praise_phrases (phrase, created_at) VALUES (?, ?)",
                (line, now),
            )
            created.append({"id": cur.lastrowid, "phrase": line, "created_at": now})
    return created


@app.delete("/api/praise/{phrase_id}")
def api_delete_praise(phrase_id: int):
    with get_db() as conn:
        row = conn.execute("SELECT id FROM praise_phrases WHERE id = ?", (phrase_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Phrase not found")
        conn.execute("DELETE FROM praise_phrases WHERE id = ?", (phrase_id,))
    return {"deleted": phrase_id}


class UserQuestToggle(BaseModel):
    enabled: bool


class QuestCategoryCreate(BaseModel):
    name: str


class QuestCategoryUpdate(BaseModel):
    name: Optional[str] = None
    active: Optional[bool] = None


class QuestTaskCreate(BaseModel):
    titles: str


class QuestConfigUpdate(BaseModel):
    quest_completion_bonus: int = 5
    streak_3_bonus: int = 5
    streak_7_bonus: int = 10
    nudge_enabled: bool = True
    nudge_hour_et: int = 18
    nudge_message: str = ""


class QuestSendNowRequest(BaseModel):
    telegram_user_id: Optional[str] = None
    force_reroll: bool = False


@app.patch("/api/users/{telegram_user_id}/quests")
def api_toggle_user_quests(telegram_user_id: str, req: UserQuestToggle):
    with get_db() as conn:
        row = conn.execute(
            "SELECT telegram_user_id FROM users WHERE telegram_user_id = ?", (telegram_user_id,)
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="User not found")
        conn.execute(
            "UPDATE users SET quests_enabled = ?, updated_at = ? WHERE telegram_user_id = ?",
            (1 if req.enabled else 0, utc_now_iso(), telegram_user_id),
        )
    return {"telegram_user_id": telegram_user_id, "quests_enabled": req.enabled}


class UserExcludedCategoriesUpdate(BaseModel):
    category_ids: list[int] = []


@app.put("/api/users/{telegram_user_id}/quests/excluded-categories")
def api_set_user_excluded_quest_categories(telegram_user_id: str, req: UserExcludedCategoriesUpdate):
    with get_db() as conn:
        row = conn.execute(
            "SELECT telegram_user_id FROM users WHERE telegram_user_id = ?", (telegram_user_id,)
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="User not found")
        valid_ids = {
            int(r["id"])
            for r in conn.execute("SELECT id FROM quest_categories").fetchall()
        }
        cleaned = sorted({int(cid) for cid in req.category_ids if int(cid) in valid_ids})
        now_iso = utc_now_iso()
        conn.execute(
            "DELETE FROM user_excluded_quest_categories WHERE telegram_user_id = ?",
            (telegram_user_id,),
        )
        for cid in cleaned:
            conn.execute(
                "INSERT INTO user_excluded_quest_categories (telegram_user_id, category_id, created_at) VALUES (?, ?, ?)",
                (telegram_user_id, cid, now_iso),
            )
    return {
        "telegram_user_id": telegram_user_id,
        "excluded_quest_category_ids": cleaned,
    }


@app.get("/api/quest-categories")
def api_list_quest_categories():
    with get_db() as conn:
        cats = conn.execute("SELECT * FROM quest_categories ORDER BY id ASC").fetchall()
        tasks = conn.execute("SELECT * FROM quest_tasks ORDER BY id ASC").fetchall()
        af_rows = conn.execute(
            """
            SELECT a.id, a.task_id, a.telegram_user_id, a.original_name, a.created_at,
                   CASE WHEN COALESCE(a.telegram_file_id, '') != '' THEN 1 ELSE 0 END AS stored_on_telegram,
                   COALESCE(u.display_name, '') AS user_display_name
            FROM quest_task_audio a
            LEFT JOIN users u ON u.telegram_user_id = a.telegram_user_id
            ORDER BY a.telegram_user_id ASC, a.id ASC
            """
        ).fetchall()
    audio_by_task: dict[int, list[dict[str, Any]]] = {}
    for af in af_rows:
        audio_by_task.setdefault(int(af["task_id"]), []).append(dict(af))
    by_cat: dict[int, list[dict[str, Any]]] = {}
    for t in tasks:
        td = dict(t)
        td["audio_files"] = audio_by_task.get(int(t["id"]), [])
        by_cat.setdefault(int(t["category_id"]), []).append(td)
    return [
        {
            "id": c["id"],
            "name": c["name"],
            "active": bool(c["active"]),
            "created_at": c["created_at"],
            "tasks": by_cat.get(int(c["id"]), []),
        }
        for c in cats
    ]


@app.post("/api/quest-categories")
def api_create_quest_category(req: QuestCategoryCreate):
    name = req.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Category name is required.")
    now = utc_now_iso()
    with get_db() as conn:
        cur = conn.execute(
            "INSERT INTO quest_categories (name, active, created_at) VALUES (?, 1, ?)",
            (name, now),
        )
        cat_id = cur.lastrowid
    return {"id": cat_id, "name": name, "active": True, "tasks": [], "created_at": now}


@app.patch("/api/quest-categories/{category_id}")
def api_update_quest_category(category_id: int, req: QuestCategoryUpdate):
    with get_db() as conn:
        row = conn.execute("SELECT * FROM quest_categories WHERE id = ?", (category_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Category not found")
        new_name = req.name.strip() if req.name is not None else row["name"]
        if not new_name:
            raise HTTPException(status_code=400, detail="Category name cannot be empty.")
        new_active = (1 if req.active else 0) if req.active is not None else row["active"]
        conn.execute(
            "UPDATE quest_categories SET name = ?, active = ? WHERE id = ?",
            (new_name, new_active, category_id),
        )
    return {"id": category_id, "name": new_name, "active": bool(new_active)}


@app.delete("/api/quest-categories/{category_id}")
def api_delete_quest_category(category_id: int):
    with get_db() as conn:
        row = conn.execute("SELECT id FROM quest_categories WHERE id = ?", (category_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Category not found")
        conn.execute("DELETE FROM user_excluded_quest_categories WHERE category_id = ?", (category_id,))
        conn.execute("DELETE FROM quest_categories WHERE id = ?", (category_id,))
    return {"deleted": category_id}


@app.post("/api/quest-categories/{category_id}/tasks")
def api_add_quest_tasks(category_id: int, req: QuestTaskCreate):
    lines = [line.strip() for line in req.titles.splitlines() if line.strip()]
    if not lines:
        raise HTTPException(status_code=400, detail="Enter at least one task.")
    now = utc_now_iso()
    created = []
    with get_db() as conn:
        cat = conn.execute("SELECT id FROM quest_categories WHERE id = ?", (category_id,)).fetchone()
        if not cat:
            raise HTTPException(status_code=404, detail="Category not found")
        for line in lines:
            cur = conn.execute(
                "INSERT INTO quest_tasks (category_id, title, active, created_at) VALUES (?, ?, 1, ?)",
                (category_id, line, now),
            )
            created.append({"id": cur.lastrowid, "category_id": category_id, "title": line, "active": 1, "created_at": now})
    return created


class TelegramAudioCaptureRequest(BaseModel):
    telegram_user_id: str = ""


@app.post("/api/quest-tasks/{task_id}/audio/telegram-capture")
async def api_start_telegram_audio_capture(task_id: int, req: TelegramAudioCaptureRequest):
    admin_ids = get_admin_chat_ids()
    if not admin_ids:
        raise HTTPException(status_code=400, detail="No admin is configured yet (set ADMIN_CHAT_ID in Railway or mark a user as Admin).")
    target_uid = (req.telegram_user_id or "").strip()
    with get_db() as conn:
        trow = conn.execute(
            """
            SELECT t.id, t.title, c.name AS category_name
            FROM quest_tasks t
            JOIN quest_categories c ON c.id = t.category_id
            WHERE t.id = ?
            """,
            (task_id,),
        ).fetchone()
        if not trow:
            raise HTTPException(status_code=404, detail="Quest task not found")
        target_label = "🎲 Random Pool (All Users)"
        if target_uid:
            urow = conn.execute(
                "SELECT display_name FROM users WHERE telegram_user_id = ?", (target_uid,)
            ).fetchone()
            target_label = f"👤 {urow['display_name'] if urow else target_uid}"
        cap_payload = json.dumps(
            {
                "task_id": task_id,
                "task_title": f"[{trow['category_name']}] {trow['title']}",
                "telegram_user_id": target_uid,
                "target_label": target_label,
            }
        )
        conn.execute(
            "INSERT INTO bot_state(key, value) VALUES('admin_audio_capture', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (cap_payload,),
        )
    if tg_client.configured:
        await notify_admins_text(
            tg_client,
            f"🎧 Ready to save audio for [{trow['category_name']}] {trow['title']}\n"
            f"Target: {target_label}\n\n"
            f"Send one or more audio files right here in Telegram — they stay on Telegram's servers (0 bytes on Railway). Tap Done when finished:",
            reply_markup={"inline_keyboard": [[{"text": "✅ Done Adding Audio", "callback_data": "action:done_audio_capture"}]]},
            log_label="audio capture prompt",
        )
    return {"status": "listening", "task_id": task_id, "target_label": target_label}


@app.post("/api/quest-tasks/{task_id}/audio")
async def api_upload_quest_task_audio(
    task_id: int,
    file: UploadFile = File(...),
    telegram_user_id: str = Form(""),
):
    with get_db() as conn:
        trow = conn.execute("SELECT id FROM quest_tasks WHERE id = ?", (task_id,)).fetchone()
        if not trow:
            raise HTTPException(status_code=404, detail="Quest task not found")
    raw_name = Path(file.filename or "audio.mp3").name
    ext = Path(raw_name).suffix.lower() or ".mp3"
    if ext not in {".mp3", ".m4a", ".ogg", ".wav", ".aac", ".flac", ".opus", ".mp4"}:
        raise HTTPException(status_code=400, detail="Unsupported audio format (use mp3, m4a, ogg, wav, aac, opus)")
    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="Empty audio file")
    if len(content) > 50 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="Audio file exceeds Telegram's 50 MB limit")
    local_name = f"task_{task_id}_{uuid.uuid4().hex[:12]}{ext}"
    (AUDIO_DIR / local_name).write_bytes(content)
    uid = (telegram_user_id or "").strip()
    now = utc_now_iso()
    with get_db() as conn:
        cur = conn.execute(
            """
            INSERT INTO quest_task_audio (task_id, telegram_user_id, local_filename, original_name, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (task_id, uid, local_name, raw_name, now),
        )
        aid = cur.lastrowid
    return {"id": aid, "task_id": task_id, "telegram_user_id": uid, "original_name": raw_name}


@app.delete("/api/quest-task-audio/{audio_id}")
def api_delete_quest_task_audio(audio_id: int):
    with get_db() as conn:
        row = conn.execute("SELECT local_filename FROM quest_task_audio WHERE id = ?", (audio_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Audio file not found")
        conn.execute("DELETE FROM quest_task_audio WHERE id = ?", (audio_id,))
    if row["local_filename"]:
        try:
            p = AUDIO_DIR / row["local_filename"]
            if p.exists():
                p.unlink()
        except Exception:
            pass
    return {"deleted": audio_id}


@app.delete("/api/quest-tasks/{task_id}")
def api_delete_quest_task(task_id: int):
    with get_db() as conn:
        row = conn.execute("SELECT id FROM quest_tasks WHERE id = ?", (task_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Task not found")
        conn.execute("DELETE FROM quest_tasks WHERE id = ?", (task_id,))
    return {"deleted": task_id}


@app.get("/api/quests/config")
def api_get_quest_config():
    with get_db() as conn:
        s = get_settings(conn)
        return {
            "quest_completion_bonus": s.get("quest_completion_bonus", 5),
            "quest_send_hour_et": s.get("quest_send_hour_et", 6),
            "streak_3_bonus": s.get("streak_3_bonus", 5),
            "streak_7_bonus": s.get("streak_7_bonus", 10),
            "nudge_enabled": bool(s.get("nudge_enabled", 1)),
            "nudge_hour_et": s.get("nudge_hour_et", 18),
            "nudge_message": get_text_setting(conn, "nudge_message"),
        }


@app.put("/api/quests/config")
def api_update_quest_config(req: QuestConfigUpdate):
    if (
        req.quest_completion_bonus < 0
        or req.streak_3_bonus < 0
        or req.streak_7_bonus < 0
        or not (0 <= req.nudge_hour_et <= 23)
    ):
        raise HTTPException(status_code=400, detail="Invalid quest or nudge settings.")
    with get_db() as conn:
        for key, val in [
            ("quest_completion_bonus", str(req.quest_completion_bonus)),
            ("streak_3_bonus", str(req.streak_3_bonus)),
            ("streak_7_bonus", str(req.streak_7_bonus)),
            ("nudge_enabled", "1" if req.nudge_enabled else "0"),
            ("nudge_hour_et", str(req.nudge_hour_et)),
            ("nudge_message", req.nudge_message.strip()),
        ]:
            conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, val),
            )
    return api_get_quest_config()


class CustomQuestTaskCreate(BaseModel):
    task_title: str
    category_name: str = "Custom"


@app.post("/api/users/{telegram_user_id}/quests/custom-task")
async def api_add_custom_quest_task(telegram_user_id: str, req: CustomQuestTaskCreate):
    title = req.task_title.strip()
    cat_name = (req.category_name or "Custom").strip() or "Custom"
    if not title:
        raise HTTPException(status_code=400, detail="Task description cannot be empty")
    now = utc_now_iso()
    with get_db() as conn:
        user = conn.execute(
            "SELECT * FROM users WHERE telegram_user_id = ?", (telegram_user_id,)
        ).fetchone()
        if not user:
            raise HTTPException(status_code=404, detail="User not found")
        quest, _ = get_active_quest_items(conn, telegram_user_id)
        if not quest:
            settings = get_settings(conn)
            send_hour = settings.get("quest_send_hour_et", 6)
            tz_row = conn.execute("SELECT timezone FROM users WHERE telegram_user_id = ?", (telegram_user_id,)).fetchone()
            user_tz = (tz_row["timezone"] if (tz_row and tz_row["timezone"]) else DEFAULT_USER_TIMEZONE)
            quest_date = current_quest_date_str(send_hour=send_hour, tz_name=user_tz)
            window_start, window_end = quest_window_for_date(quest_date, send_hour=send_hour, tz_name=user_tz)
            cur = conn.execute(
                """
                INSERT INTO daily_quests (telegram_user_id, quest_date, window_start, window_end, bonus_awarded, streak_bonus_awarded, nudge_sent, created_at)
                VALUES (?, ?, ?, ?, 0, 0, 0, ?)
                """,
                (telegram_user_id, quest_date, window_start, window_end, now),
            )
            quest_id = cur.lastrowid
        else:
            quest_id = quest["id"]
        cur = conn.execute(
            """
            INSERT INTO daily_quest_items (quest_id, category_id, category_name, task_id, task_title, status, is_bonus, is_custom)
            VALUES (?, NULL, ?, NULL, ?, 'pending', 0, 1)
            """,
            (quest_id, cat_name, title),
        )
        item_id = cur.lastrowid
        menu_markup = build_main_menu_markup(conn, telegram_user_id)
        chat_id = user["chat_id"]

    if tg_client.configured and chat_id:
        try:
            await tg_client.send_text(
                chat_id,
                f"📌 New custom task assigned!\n[{cat_name}] {title}\n\nTap 📋 Tasks below when you're ready to submit your verification photo.",
                reply_markup=menu_markup,
            )
        except Exception as exc:
            logger.error("Failed notifying user %s about custom task: %s", telegram_user_id, exc)
    return {
        "id": item_id,
        "quest_id": quest_id,
        "category_name": cat_name,
        "task_title": title,
        "status": "pending",
        "is_custom": True,
    }


@app.delete("/api/quest-items/{item_id}")
def api_delete_quest_item(item_id: int):
    with get_db() as conn:
        cur = conn.execute("DELETE FROM daily_quest_items WHERE id = ?", (item_id,))
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="Quest item not found")
    return {"deleted": item_id}


@app.post("/api/quests/send-now")
async def api_send_quests_now(req: Optional[QuestSendNowRequest] = None):
    target_uid = req.telegram_user_id if req else None
    force_reroll = req.force_reroll if req else False
    with get_db() as conn:
        send_hour = get_settings(conn).get("quest_send_hour_et", 6)
        quest_date = current_quest_date_str(send_hour=send_hour)
        if target_uid:
            users = conn.execute(
                "SELECT * FROM users WHERE telegram_user_id = ?", (target_uid,)
            ).fetchall()
        else:
            users = conn.execute(
                "SELECT * FROM users WHERE quests_enabled = 1"
            ).fetchall()
    results = []
    for u in users:
        res = await send_quest_to_user(tg_client, u, quest_date, force_reroll=force_reroll)
        results.append(res)
    return {"quest_date": quest_date, "results": results}


class UserLockboxUpdate(BaseModel):
    device_id: str = ""
    client_id: Optional[str] = None
    client_secret: Optional[str] = None
    clear_custom_credentials: bool = False


@app.get("/api/lockbox/info")
def api_lockbox_info():
    return {
        "configured": igloo_client.configured,
        "default_device_id": IGLOO_DEFAULT_DEVICE_ID,
        "approval_hours_active": is_lockbox_approval_hours(),
    }


class UserAdminToggleRequest(BaseModel):
    is_admin: bool


@app.put("/api/users/{telegram_user_id}/admin")
def api_toggle_user_admin(telegram_user_id: str, req: UserAdminToggleRequest):
    with get_db() as conn:
        user = conn.execute(
            "SELECT telegram_user_id, display_name FROM users WHERE telegram_user_id = ?",
            (telegram_user_id,),
        ).fetchone()
        if not user:
            raise HTTPException(status_code=404, detail="User not found.")
        conn.execute(
            "UPDATE users SET is_admin = ?, updated_at = ? WHERE telegram_user_id = ?",
            (1 if req.is_admin else 0, utc_now_iso(), telegram_user_id),
        )
    return {
        "telegram_user_id": telegram_user_id,
        "display_name": user["display_name"],
        "is_admin": bool(req.is_admin),
    }


@app.patch("/api/users/{telegram_user_id}/lockbox")
def api_set_user_lockbox(telegram_user_id: str, req: UserLockboxUpdate):
    dev_id = req.device_id.strip()
    with get_db() as conn:
        row = conn.execute(
            "SELECT lockbox_client_id, lockbox_client_secret FROM users WHERE telegram_user_id = ?",
            (telegram_user_id,),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="User not found")
        if req.clear_custom_credentials or not dev_id:
            new_cid = ""
            new_csec = ""
        else:
            new_cid = req.client_id.strip() if req.client_id is not None else (row["lockbox_client_id"] or "")
            if req.client_secret is not None and req.client_secret.strip():
                new_csec = req.client_secret.strip()
            elif not new_cid:
                new_csec = ""
            else:
                new_csec = row["lockbox_client_secret"] or ""
        conn.execute(
            """
            UPDATE users
            SET lockbox_device_id = ?, lockbox_client_id = ?, lockbox_client_secret = ?, updated_at = ?
            WHERE telegram_user_id = ?
            """,
            (dev_id, new_cid, new_csec, utc_now_iso(), telegram_user_id),
        )
    return {
        "telegram_user_id": telegram_user_id,
        "lockbox_device_id": dev_id,
        "lockbox_client_id": new_cid,
        "has_custom_lockbox_credentials": bool(new_cid and new_csec),
    }


@app.patch("/api/rewards/{reward_id}/lockbox")
def api_toggle_reward_lockbox(reward_id: int):
    with get_db() as conn:
        row = conn.execute("SELECT includes_lockbox_code FROM rewards WHERE id = ?", (reward_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Reward not found")
        new_val = 0 if row["includes_lockbox_code"] else 1
        conn.execute("UPDATE rewards SET includes_lockbox_code = ? WHERE id = ?", (new_val, reward_id))
    return {"id": reward_id, "includes_lockbox_code": bool(new_val)}


@app.get("/api/lockbox/requests")
def api_list_lockbox_requests(limit: int = Query(30, ge=1, le=200)):
    with get_db() as conn:
        rows = conn.execute(
            """
            SELECT
                lr.*,
                COALESCE(u.display_name, lr.telegram_user_id) AS display_name
            FROM lockbox_requests lr
            LEFT JOIN users u ON u.telegram_user_id = lr.telegram_user_id
            ORDER BY CASE WHEN lr.status = 'pending' THEN 0 ELSE 1 END ASC, lr.id DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
    return [dict(r) for r in rows]


@app.post("/api/lockbox/requests/{req_id}/approve")
async def api_approve_lockbox_request(req_id: int):
    return await review_lockbox_request(req_id, approve=True, client=tg_client)


@app.post("/api/lockbox/requests/{req_id}/deny")
async def api_deny_lockbox_request(req_id: int):
    return await review_lockbox_request(req_id, approve=False, client=tg_client)
