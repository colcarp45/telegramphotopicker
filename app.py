import asyncio
import hashlib
import hmac
import json
import logging
import os
import random
import sqlite3
import tempfile
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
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
SESSION_COOKIE_NAME = "tpp_session"
_SESSION_SECRET = (
    os.getenv("SESSION_SECRET", "").strip()
    or hashlib.sha256(f"{WEB_PASSWORD}:{TELEGRAM_BOT_TOKEN}:tpp".encode()).hexdigest()
)

RARITY_ORDER = ("basic", "uncommon", "rare")
RARITY_LABELS = {"basic": "Basic", "uncommon": "Uncommon", "rare": "Rare"}

DEFAULT_SETTINGS = {
    "clothing_points": "5",
    "verification_points": "10",
    "reroll_cost": "2",
    "reward_cost_increment": "5",
    "weight_basic": "65",
    "weight_uncommon": "25",
    "weight_rare": "10",
    "gamble_cost": "5",
    "gamble_base_chance": "70",
    "gamble_chance_decay": "15",
    "gamble_min_chance": "10",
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


def today_local_str() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def get_db() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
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

        photo_cols = {r[1] for r in conn.execute("PRAGMA table_info(photos)").fetchall()}
        if "uploader_user_id" not in photo_cols:
            conn.execute("ALTER TABLE photos ADD COLUMN uploader_user_id TEXT DEFAULT ''")

        sub_cols = {r[1] for r in conn.execute("PRAGMA table_info(submissions)").fetchall()}
        if "status" not in sub_cols:
            conn.execute("ALTER TABLE submissions ADD COLUMN status TEXT NOT NULL DEFAULT 'approved'")
        if "pending_points" not in sub_cols:
            conn.execute("ALTER TABLE submissions ADD COLUMN pending_points INTEGER NOT NULL DEFAULT 0")

        user_cols = {r[1] for r in conn.execute("PRAGMA table_info(users)").fetchall()}
        if "gamble_success_streak" not in user_cols:
            conn.execute("ALTER TABLE users ADD COLUMN gamble_success_streak INTEGER NOT NULL DEFAULT 0")

        for key, val in DEFAULT_SETTINGS.items():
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


def build_main_menu_markup() -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [{"text": "Upload Clothing Picture", "callback_data": "action:upload_clothing"}],
            [{"text": "Upload Verification Picture", "callback_data": "action:upload_verification"}],
            [{"text": "Select a Reward (3 Random Choices)", "callback_data": "action:rewards"}],
            [{"text": "Points History", "callback_data": "action:history"}],
        ]
    }


def build_rewards_message(
    points: int,
    choices: list[sqlite3.Row],
    settings: dict[str, int],
    gamble_streak: int = 0,
    can_upgrade: bool = True,
    user_costs: Optional[dict[int, int]] = None,
) -> tuple[str, dict[str, Any]]:
    if not choices:
        return (
            f"Your balance: {points} pts.\n\nNo active rewards are configured yet. Ask the admin to add rewards in the web dashboard.",
            {"inline_keyboard": [[{"text": "Back to Menu", "callback_data": "action:menu"}]]},
        )

    reroll_cost = settings.get("reroll_cost", 2)
    gamble_cost = settings.get("gamble_cost", 5)
    win_chance = get_gamble_success_chance(settings, gamble_streak)
    fail_chance = 100 - win_chance

    lines = [
        f"Your Points: {points} pts",
        "",
        "Your 3 current reward choices (stay until you pick one, upgrade, or re-roll):",
    ]
    keyboard = []
    for idx, r in enumerate(choices, start=1):
        r_label = RARITY_LABELS.get(normalize_rarity(r["rarity"]), "Basic")
        r_cost = user_costs[int(r["id"])] if (user_costs and int(r["id"]) in user_costs) else int(r["cost"])
        desc = f" — {r['description']}" if r["description"] else ""
        lines.append(f"{idx}. [{r_label}] {r['title']} ({r_cost} pts){desc}")
        keyboard.append(
            [
                {
                    "text": f"[{r_label}] {r['title']} ({r_cost} pts)",
                    "callback_data": f"redeem:{r['id']}",
                }
            ]
        )

    if can_upgrade:
        lines.append("")
        lines.append(
            f"Gamble Upgrade Odds: {win_chance}% upgrade / {fail_chance}% fail "
            f"(Cost: {gamble_cost} pts • Successful upgrades this roll: {gamble_streak})"
        )
        gamble_label = (
            f"Gamble Upgrade ({gamble_cost} pts • {win_chance}% chance)"
            if gamble_cost > 0
            else f"Gamble Upgrade (Free • {win_chance}% chance)"
        )
        keyboard.append([{"text": gamble_label, "callback_data": "action:gamble"}])
    else:
        lines.append("")
        lines.append("All current choices are already at the highest available rarity!")

    reroll_label = (
        f"Re-roll 3 New Choices ({reroll_cost} pts)"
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
            "SELECT points FROM users WHERE telegram_user_id = ?", (user_id,)
        ).fetchone()
        settings = get_settings(conn)
    points = int(user["points"]) if user else 0
    text = (
        f"Points & Rewards Menu\n"
        f"Current Balance: {points} pts\n\n"
        f"• Clothing picture: +{settings['clothing_points']} pts\n"
        f"• Verification picture: +{settings['verification_points']} pts\n\n"
        f"Choose an option below:"
    )
    await client.send_text(chat_id, text, reply_markup=build_main_menu_markup())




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
        pts = int(points_override) if points_override is not None else int(sub["pending_points"])
        user = conn.execute(
            "SELECT chat_id, display_name, points FROM users WHERE telegram_user_id = ?",
            (uid,),
        ).fetchone()
        user_chat_id = user["chat_id"] if user else uid
        user_name = user["display_name"] if user else uid

        if approve:
            new_balance = adjust_user_points(
                conn, uid, pts, f"Approved {sub_type} picture"
            )
            conn.execute(
                "UPDATE submissions SET status = 'approved', points_awarded = ? WHERE id = ?",
                (pts, submission_id),
            )
            praise_prefix = ""
            if sub_type == "verification":
                praise_rows = conn.execute("SELECT phrase FROM praise_phrases").fetchall()
                if praise_rows:
                    praise_prefix = f"{random.choice(praise_rows)['phrase']}\n\n"
            user_msg = (
                f"{praise_prefix}Your {sub_type} picture was approved! "
                f"You earned +{pts} pts (Balance: {new_balance} pts)."
            )
            result = {
                "id": submission_id,
                "status": "approved",
                "already_reviewed": False,
                "points_awarded": pts,
                "user_name": user_name,
                "new_balance": new_balance,
            }
        else:
            conn.execute(
                "UPDATE submissions SET status = 'rejected', points_awarded = 0 WHERE id = ?",
                (submission_id,),
            )
            user_msg = f"Your {sub_type} picture wasn't approved this time, so no points were awarded."
            result = {
                "id": submission_id,
                "status": "rejected",
                "already_reviewed": False,
                "points_awarded": 0,
                "user_name": user_name,
            }

    if client.configured and user_chat_id:
        try:
            await client.send_text(
                user_chat_id, user_msg, reply_markup=build_main_menu_markup()
            )
        except Exception as exc:
            logger.error("Failed notifying user %s about submission review: %s", uid, exc)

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

    if data == "action:upload_clothing":
        with get_db() as conn:
            conn.execute(
                "UPDATE users SET pending_upload_mode = 'clothing', updated_at = ? WHERE telegram_user_id = ?",
                (utc_now_iso(), user_id),
            )
        await client.answer_callback_query(cb_id)
        await client.send_text(
            chat_id,
            f"Ready for your clothing picture! Send the photo now to add it to the gallery and earn +{settings['clothing_points']} pts. (Send /cancel to cancel.)",
        )
        return

    if data == "action:upload_verification":
        with get_db() as conn:
            conn.execute(
                "UPDATE users SET pending_upload_mode = 'verification', updated_at = ? WHERE telegram_user_id = ?",
                (utc_now_iso(), user_id),
            )
        await client.answer_callback_query(cb_id)
        await client.send_text(
            chat_id,
            f"Ready for your verification picture! Send the photo now — it will be forwarded directly to the admin and earn +{settings['verification_points']} pts. (Send /cancel to cancel.)",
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
        text, markup = build_rewards_message(
            int(fresh_user["points"]), choices, settings, int(fresh_user["gamble_success_streak"]), can_up, u_costs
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
        text, markup = build_rewards_message(cur_pts, choices, settings, 0, can_up, u_costs)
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
        body, markup = build_rewards_message(cur_pts, updated_choices, settings, streak, can_up, u_costs)
        await client.send_text(chat_id, header + body, reply_markup=markup)
        return

    if data == "action:history":
        with get_db() as conn:
            fresh_user = conn.execute(
                "SELECT points FROM users WHERE telegram_user_id = ?", (user_id,)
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
        await client.answer_callback_query(cb_id)
        if not txns:
            msg = f"Your Balance: {fresh_user['points']} pts\n\nNo point activity yet."
        else:
            lines = [f"Your Balance: {fresh_user['points']} pts", "", "Recent activity:"]
            for t in txns:
                sign = "+" if t["delta"] >= 0 else ""
                lines.append(f"• {sign}{t['delta']} pts — {t['reason']}")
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

        await client.answer_callback_query(cb_id, text=f"Selected: {reward['title']}!")
        await client.send_text(
            chat_id,
            f"Reward selected: {reward['title']} (-{cost} pts)\n"
            f"Remaining balance: {new_balance} pts\n"
            f"(Next time this reward appears, its cost will be {next_cost} pts.)\n\n"
            f"I've notified the admin!",
            reply_markup=build_main_menu_markup(),
        )

        # Notify admin about the selected reward
        if ADMIN_CHAT_ID:
            handle = f" (@{username})" if username else ""
            admin_prompt = (
                f"Reward Selected!\n\n"
                f"User: {full_name}{handle}\n"
                f"Reward: {reward['title']} ({cost} pts)\n"
                f"New Reward Cost: {next_cost} pts (+{cost_inc})\n"
                f"Remaining Balance: {new_balance} pts"
            )
            try:
                await client.send_text(ADMIN_CHAT_ID, admin_prompt)
            except Exception as exc:
                logger.error("Failed to notify ADMIN_CHAT_ID on reward redemption: %s", exc)
        return

    if data.startswith("approve_sub:") or data.startswith("reject_sub:"):
        is_admin = not ADMIN_CHAT_ID or str(chat_id) == ADMIN_CHAT_ID or user_id == ADMIN_CHAT_ID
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
        try:
            res = await review_submission(
                sub_id, approve=approve, client=client, points_override=points_override
            )
        except HTTPException:
            await client.answer_callback_query(cb_id, text="Submission not found.", show_alert=True)
            return
        if res["already_reviewed"]:
            await client.answer_callback_query(cb_id, text=f"Already {res['status']}.", show_alert=True)
            return
        if approve:
            await client.answer_callback_query(cb_id, text=f"Approved! Awarded +{res['points_awarded']} pts.")
            await client.send_text(
                chat_id,
                f"Approved {res['user_name']}'s photo (+{res['points_awarded']} pts, new balance: {res['new_balance']} pts).",
            )
        else:
            await client.answer_callback_query(cb_id, text="Rejected (0 pts awarded).")
            await client.send_text(chat_id, f"Rejected {res['user_name']}'s photo (no points awarded).")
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
        await client.send_text(chat_id, "Cancelled pending upload.", reply_markup=build_main_menu_markup())
        return

    if text.startswith("/addreward"):
        is_admin = not ADMIN_CHAT_ID or str(chat_id) == ADMIN_CHAT_ID or user_id == ADMIN_CHAT_ID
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
        is_admin = not ADMIN_CHAT_ID or str(chat_id) == ADMIN_CHAT_ID or user_id == ADMIN_CHAT_ID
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

    file_id = None
    file_unique_id = None

    if message.get("photo"):
        largest = message["photo"][-1]
        file_id = largest["file_id"]
        file_unique_id = largest["file_unique_id"]
    elif message.get("document") and str(message["document"].get("mime_type", "")).startswith("image/"):
        doc = message["document"]
        file_id = doc["file_id"]
        file_unique_id = doc["file_unique_id"]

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

    if upload_mode == "verification":
        local_filename = await client.download_file(file_id, UPLOADS_DIR)
        pts = settings["verification_points"]
        now = utc_now_iso()
        with get_db() as conn:
            cur = conn.execute(
                """
                INSERT INTO submissions (telegram_user_id, submission_type, local_filename, caption, points_awarded, pending_points, status, created_at)
                VALUES (?, 'verification', ?, ?, 0, ?, 'pending', ?)
                """,
                (user_id, local_filename, caption, pts, now),
            )
            sub_id = cur.lastrowid
            conn.execute(
                "UPDATE users SET pending_upload_mode = NULL, updated_at = ? WHERE telegram_user_id = ?",
                (now, user_id),
            )

        if ADMIN_CHAT_ID:
            handle = f" (@{username})" if username else ""
            admin_cap = (
                f"Verification picture from {full_name}{handle}\n"
                f"Pending approval — choose points below:"
            )
            if caption:
                admin_cap += f"\nCaption: {caption}"
            approval_markup = build_approval_markup(sub_id)
            try:
                await client.send_photo_file(
                    ADMIN_CHAT_ID,
                    UPLOADS_DIR / local_filename,
                    caption=admin_cap,
                    reply_markup=approval_markup,
                )
            except Exception as exc:
                logger.error("Failed to forward verification photo to ADMIN_CHAT_ID: %s", exc)

        await client.send_text(
            chat_id,
            "Verification picture received and sent to the admin for approval! You'll receive your points once approved.",
            reply_markup=build_main_menu_markup(),
        )
        return

    # Clothing picture (default gallery upload + points)
    with get_db() as conn:
        existing = conn.execute(
            "SELECT id FROM photos WHERE telegram_file_unique_id = ?", (file_unique_id,)
        ).fetchone()
        if existing:
            conn.execute(
                "UPDATE users SET pending_upload_mode = NULL, updated_at = ? WHERE telegram_user_id = ?",
                (utc_now_iso(), user_id),
            )
            await client.send_text(chat_id, "That clothing picture is already in the gallery!")
            return

    local_filename = await client.download_file(file_id, UPLOADS_DIR)
    pts = settings["clothing_points"]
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
        cur = conn.execute(
            """
            INSERT INTO submissions (telegram_user_id, submission_type, local_filename, caption, points_awarded, pending_points, status, created_at)
            VALUES (?, 'clothing', ?, ?, 0, ?, 'pending', ?)
            """,
            (user_id, local_filename, caption, pts, now),
        )
        sub_id = cur.lastrowid
        conn.execute(
            "UPDATE users SET pending_upload_mode = NULL, updated_at = ? WHERE telegram_user_id = ?",
            (now, user_id),
        )

    if ADMIN_CHAT_ID:
        handle = f" (@{username})" if username else ""
        admin_cap = (
            f"New clothing picture from {full_name}{handle} (added to web gallery)\n"
            f"Pending approval — choose points below:"
        )
        if caption:
            admin_cap += f"\nCaption: {caption}"
        approval_markup = build_approval_markup(sub_id)
        try:
            await client.send_photo_file(
                ADMIN_CHAT_ID,
                UPLOADS_DIR / local_filename,
                caption=admin_cap,
                reply_markup=approval_markup,
            )
        except Exception as exc:
            logger.error("Failed to forward clothing photo to ADMIN_CHAT_ID: %s", exc)

    await client.send_text(
        chat_id,
        "Clothing picture saved to the gallery and sent for admin approval! You'll receive your points once approved.",
        reply_markup=build_main_menu_markup(),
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


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    stop_event = asyncio.Event()
    poll_task = None
    if not DISABLE_POLLING:
        poll_task = asyncio.create_task(poll_telegram_loop(stop_event))
    try:
        yield
    finally:
        stop_event.set()
        if poll_task:
            poll_task.cancel()
            try:
                await poll_task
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
        "admin_configured": bool(ADMIN_CHAT_ID),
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
            "url": f"/uploads/{r['local_filename']}",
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
            "url": f"/uploads/{r['local_filename']}",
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
            "INSERT INTO rewards (title, description, cost, base_cost, times_redeemed, rarity, active, created_at) VALUES (?, ?, ?, ?, 0, ?, 1, ?)",
            (title, req.description.strip(), req.cost, req.cost, normalize_rarity(req.rarity), utc_now_iso()),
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
    result = []
    for u in users:
        choice_titles = []
        if u["current_reward_choices"]:
            try:
                ids = json.loads(u["current_reward_choices"])
                choice_titles = [rewards_map[int(i)] for i in ids if int(i) in rewards_map]
            except (ValueError, TypeError):
                choice_titles = []
        result.append(
            {
                "telegram_user_id": u["telegram_user_id"],
                "chat_id": u["chat_id"],
                "display_name": u["display_name"],
                "username": u["username"],
                "points": u["points"],
                "photo_count": u["photo_count"],
                "sent_today_count": u["sent_today_count"],
                "current_choices": choice_titles,
                "updated_at": u["updated_at"],
            }
        )
    return result


@app.post("/api/users/{telegram_user_id}/points")
def api_adjust_user_points(telegram_user_id: str, req: PointsAdjustRequest):
    with get_db() as conn:
        row = conn.execute(
            "SELECT telegram_user_id FROM users WHERE telegram_user_id = ?", (telegram_user_id,)
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="User not found")
        new_balance = adjust_user_points(conn, telegram_user_id, req.delta, req.reason.strip() or "Manual adjustment")
    return {"telegram_user_id": telegram_user_id, "points": new_balance}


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
            "url": f"/uploads/{r['local_filename']}",
            "caption": r["caption"],
            "points_awarded": r["points_awarded"],
            "pending_points": r["pending_points"],
            "status": r["status"],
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
        submission_id, approve=True, client=tg_client, points_override=pts_override
    )


@app.post("/api/submissions/{submission_id}/reject")
async def api_reject_submission(submission_id: int):
    return await review_submission(submission_id, approve=False, client=tg_client)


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
