"""
Personal Dietician — Database Layer
"""

from __future__ import annotations
from typing import Optional, List

import sqlite3
import json
from datetime import date, datetime
from config import DB_PATH


def get_conn():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db():
    conn = get_conn()
    # An older meal_plans table (one row per date and slot, unused since) blocks the new one:
    # keep its rows under another name.
    cols = [r[1] for r in conn.execute("PRAGMA table_info(meal_plans)")]
    if cols and "household_id" not in cols:
        conn.execute("ALTER TABLE meal_plans RENAME TO meal_plans_legacy")
        conn.commit()
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS fridge_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL DEFAULT '',
            name TEXT NOT NULL,
            quantity TEXT DEFAULT '',
            category TEXT DEFAULT 'other',
            added_at TEXT DEFAULT (datetime('now')),
            UNIQUE(user_id, name)
        );

        CREATE TABLE IF NOT EXISTS food_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            log_date TEXT NOT NULL,
            user_id TEXT NOT NULL,
            time_logged TEXT DEFAULT (datetime('now')),
            description TEXT NOT NULL,
            calories INTEGER DEFAULT 0,
            protein INTEGER DEFAULT 0,
            fiber INTEGER DEFAULT 0,
            carbs INTEGER DEFAULT 0,
            fat INTEGER DEFAULT 0,
            source TEXT DEFAULT 'manual',
            photo_analysis TEXT DEFAULT '',
            meal_ref TEXT DEFAULT ''
        );

        CREATE TABLE IF NOT EXISTS reminder_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            log_date TEXT NOT NULL,
            reminder_type TEXT NOT NULL,
            reminder_time TEXT NOT NULL,
            acknowledged INTEGER DEFAULT 0,
            ack_at TEXT,
            UNIQUE(log_date, reminder_type, reminder_time)
        );

        CREATE TABLE IF NOT EXISTS weekly_protein_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            week_start TEXT NOT NULL,
            protein_type TEXT NOT NULL,
            used_date TEXT NOT NULL,
            UNIQUE(week_start, protein_type)
        );

        CREATE TABLE IF NOT EXISTS grocery_lists (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            week_start TEXT NOT NULL,
            items_json TEXT NOT NULL,
            generated_at TEXT DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS quick_log_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            description TEXT UNIQUE NOT NULL,
            calories INTEGER DEFAULT 0,
            protein INTEGER DEFAULT 0,
            fiber INTEGER DEFAULT 0,
            times_used INTEGER DEFAULT 1,
            last_used TEXT DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS meal_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            dish_name TEXT NOT NULL,
            plan_date TEXT NOT NULL,
            meal_slot TEXT NOT NULL,
            logged_at TEXT DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS purchase_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            item_name TEXT NOT NULL,
            quantity TEXT DEFAULT '',
            unit_price TEXT DEFAULT '',
            store TEXT DEFAULT '',
            purchased_at TEXT DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS chat_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL,
            role TEXT NOT NULL,
            content TEXT NOT NULL,
            chat_date TEXT NOT NULL,
            created_at TEXT DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS workout_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL,
            log_date TEXT NOT NULL,
            time TEXT DEFAULT '',
            duration_min INTEGER DEFAULT 45,
            label TEXT DEFAULT '',
            calories_burned INTEGER DEFAULT 0,
            source TEXT DEFAULT 'manual',
            created_at TEXT DEFAULT (datetime('now')),
            UNIQUE(user_id, log_date)
        );

        -- One row per Claude API call: tokens and estimated cost (usage.py).
        CREATE TABLE IF NOT EXISTS api_usage (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT DEFAULT (datetime('now')),
            user_id TEXT NOT NULL DEFAULT '',
            purpose TEXT NOT NULL,
            model TEXT NOT NULL,
            input_tokens INTEGER DEFAULT 0,
            output_tokens INTEGER DEFAULT 0,
            cache_write_tokens INTEGER DEFAULT 0,
            cache_read_tokens INTEGER DEFAULT 0,
            cost REAL DEFAULT 0,
            stop_reason TEXT DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS idx_api_usage_user ON api_usage(user_id, created_at);

        -- Day totals from Apple Health (Active Energy covers workouts and walks). A sync can
        -- run several times a day; each one sends the day's running totals.
        CREATE TABLE IF NOT EXISTS daily_activity (
            user_id TEXT NOT NULL,
            log_date TEXT NOT NULL,
            active_energy INTEGER DEFAULT 0,
            steps INTEGER DEFAULT 0,
            updated_at TEXT DEFAULT (datetime('now')),
            PRIMARY KEY (user_id, log_date)
        );

        -- Planned extra calories for a day (drinks, dinner out). calories = 0 cancels the
        -- user's usual event (users.usual_events) on that date.
        CREATE TABLE IF NOT EXISTS planned_events (
            user_id TEXT NOT NULL,
            event_date TEXT NOT NULL,
            label TEXT NOT NULL,
            calories INTEGER NOT NULL,
            created_at TEXT DEFAULT (datetime('now')),
            PRIMARY KEY (user_id, event_date)
        );

        -- Household recipe library. household_id is the resolved fridge ID (get_fridge_id),
        -- so a shared fridge also shares recipes and meal plans. Totals are for the whole recipe.
        CREATE TABLE IF NOT EXISTS recipes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            household_id TEXT NOT NULL,
            title TEXT NOT NULL,
            source TEXT DEFAULT '',
            servings REAL DEFAULT 4,
            ingredients TEXT DEFAULT '[]',
            steps TEXT DEFAULT '[]',
            tags TEXT DEFAULT '[]',
            calories INTEGER DEFAULT 0,
            protein REAL DEFAULT 0,
            fiber REAL DEFAULT 0,
            cooked_weight_g REAL DEFAULT 0,
            notes TEXT DEFAULT '',
            created_by TEXT DEFAULT '',
            created_at TEXT DEFAULT (datetime('now')),
            updated_at TEXT DEFAULT (datetime('now'))
        );
        CREATE INDEX IF NOT EXISTS idx_recipes_household ON recipes(household_id);

        -- Whether a past day's log is complete: 'complete' (the user says so, even with a meal
        -- missing) or 'untracked' (counts as on budget whatever was logged). No row = judge it.
        CREATE TABLE IF NOT EXISTS day_status (
            user_id TEXT NOT NULL,
            log_date TEXT NOT NULL,
            status TEXT NOT NULL,
            PRIMARY KEY (user_id, log_date)
        );

        -- A photo for a food that isn't a recipe (chai, a shake), shared by the household and
        -- shown on any log entry whose description names that food. name_key is normalized.
        CREATE TABLE IF NOT EXISTS food_images (
            household_id TEXT NOT NULL,
            name_key TEXT NOT NULL,
            label TEXT NOT NULL,
            mime TEXT NOT NULL,
            data BLOB NOT NULL,
            version INTEGER DEFAULT 1,
            updated_at TEXT DEFAULT (datetime('now')),
            PRIMARY KEY (household_id, name_key)
        );

        -- A recipe's picture: kind 'art' (drawn by Claude, SVG) or 'photo' (taken by the user,
        -- JPEG). version goes up on every change so image URLs can be cached forever.
        CREATE TABLE IF NOT EXISTS recipe_images (
            recipe_id INTEGER NOT NULL,
            household_id TEXT NOT NULL,
            kind TEXT NOT NULL,
            mime TEXT NOT NULL,
            data BLOB NOT NULL,
            version INTEGER DEFAULT 1,
            updated_at TEXT DEFAULT (datetime('now')),
            PRIMARY KEY (recipe_id, kind)
        );

        -- One meal plan per household per week (week_start = Monday). JSON columns hold the
        -- generated plan, grocery list (with checked state) and prep-day schedule.
        CREATE TABLE IF NOT EXISTS meal_plans (
            household_id TEXT NOT NULL,
            week_start TEXT NOT NULL,
            plan TEXT NOT NULL,
            grocery TEXT DEFAULT '[]',
            prep TEXT DEFAULT '[]',
            created_at TEXT DEFAULT (datetime('now')),
            updated_at TEXT DEFAULT (datetime('now')),
            PRIMARY KEY (household_id, week_start)
        );

        CREATE TABLE IF NOT EXISTS vacation_days (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL,
            log_date TEXT NOT NULL,
            created_at TEXT DEFAULT (datetime('now')),
            UNIQUE(user_id, log_date)
        );

        CREATE TABLE IF NOT EXISTS weight_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL,
            log_date TEXT NOT NULL,
            weight REAL NOT NULL,
            created_at TEXT DEFAULT (datetime('now')),
            UNIQUE(user_id, log_date)
        );

        CREATE TABLE IF NOT EXISTS users (
            google_id TEXT PRIMARY KEY,
            email TEXT NOT NULL,
            name TEXT NOT NULL,
            picture TEXT DEFAULT '',
            calories_min INTEGER DEFAULT 1800,
            calories_max INTEGER DEFAULT 2000,
            protein_target INTEGER DEFAULT 150,
            fiber_target INTEGER DEFAULT 30,
            timezone TEXT DEFAULT 'America/Chicago',
            fridge_group TEXT DEFAULT '',
            created_at TEXT DEFAULT (datetime('now')),
            updated_at TEXT DEFAULT (datetime('now'))
        );

        -- MCP connector OAuth (mcp_auth.py). Codes and tokens are stored as SHA-256 hashes.
        CREATE TABLE IF NOT EXISTS mcp_auth_requests (
            id TEXT PRIMARY KEY,
            client_id TEXT NOT NULL,
            params TEXT NOT NULL,
            expires_at REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS mcp_auth_codes (
            code_hash TEXT PRIMARY KEY,
            client_id TEXT NOT NULL,
            user_id TEXT NOT NULL,
            data TEXT NOT NULL,
            expires_at REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS mcp_tokens (
            token_hash TEXT PRIMARY KEY,
            kind TEXT NOT NULL,              -- 'access' | 'refresh'
            grant_id TEXT NOT NULL,          -- ties an access/refresh pair to one sign-in
            client_id TEXT NOT NULL,
            user_id TEXT NOT NULL,
            scopes TEXT NOT NULL,
            resource TEXT,
            expires_at INTEGER NOT NULL,
            used INTEGER DEFAULT 0,          -- refresh token already rotated
            created_at TEXT DEFAULT (datetime('now'))
        );
        CREATE INDEX IF NOT EXISTS idx_mcp_tokens_grant ON mcp_tokens(grant_id);
    """)

    for col_sql in [
        "ALTER TABLE fridge_items ADD COLUMN quantity TEXT DEFAULT ''",
        "ALTER TABLE fridge_items ADD COLUMN user_id TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE food_log ADD COLUMN fiber INTEGER DEFAULT 0",
        "ALTER TABLE quick_log_history ADD COLUMN fiber INTEGER DEFAULT 0",
        "ALTER TABLE users ADD COLUMN calories_min INTEGER DEFAULT 1800",
        "ALTER TABLE users ADD COLUMN timezone TEXT DEFAULT 'America/Chicago'",
        "ALTER TABLE workout_log ADD COLUMN source TEXT DEFAULT 'manual'",
        "ALTER TABLE food_log ADD COLUMN quantity INTEGER DEFAULT 1",
        "ALTER TABLE users ADD COLUMN fridge_group TEXT DEFAULT ''",
        "ALTER TABLE users ADD COLUMN weight_target REAL DEFAULT 0",
        "ALTER TABLE users ADD COLUMN tdee INTEGER DEFAULT 0",
        "ALTER TABLE users ADD COLUMN sex TEXT DEFAULT ''",
        "ALTER TABLE users ADD COLUMN birth_year INTEGER DEFAULT 0",
        "ALTER TABLE users ADD COLUMN height_cm REAL DEFAULT 0",
        "ALTER TABLE users ADD COLUMN usual_events TEXT DEFAULT '[]'",
        "ALTER TABLE users ADD COLUMN plan_prefs TEXT DEFAULT '{}'",
        "ALTER TABLE recipes ADD COLUMN cook_minutes INTEGER DEFAULT 0",
        "ALTER TABLE recipes ADD COLUMN estimated INTEGER DEFAULT 0",
    ]:
        try:
            conn.execute(col_sql)
        except sqlite3.OperationalError:
            pass

    try:
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_fridge_user_name ON fridge_items(user_id, name)")
    except sqlite3.OperationalError:
        pass

    conn.commit()
    conn.close()


# ── Fridge ───────────────────────────────────────

def get_fridge_items(user_id):
    conn = get_conn()
    rows = conn.execute("SELECT id, name, quantity, category, added_at FROM fridge_items WHERE user_id = ? ORDER BY category, name", (user_id,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]

def add_fridge_item(user_id, name, category="other", quantity=""):
    conn = get_conn()
    try:
        conn.execute("INSERT INTO fridge_items (user_id, name, category, quantity) VALUES (?, ?, ?, ?) ON CONFLICT(user_id, name) DO UPDATE SET quantity = excluded.quantity, added_at = datetime('now')", (user_id, name.strip(), category, quantity))
        conn.commit()
    finally:
        conn.close()

def add_fridge_items_bulk(user_id, items):
    conn = get_conn()
    try:
        for item in items:
            if isinstance(item, dict):
                name = item.get("name", "").strip()
                qty = item.get("quantity", "")
                cat = item.get("category", "other")
                if name:
                    conn.execute("INSERT INTO fridge_items (user_id, name, quantity, category) VALUES (?, ?, ?, ?) ON CONFLICT(user_id, name) DO UPDATE SET quantity = excluded.quantity, category = excluded.category, added_at = datetime('now')", (user_id, name, qty, cat))
            elif isinstance(item, str) and item.strip():
                conn.execute("INSERT INTO fridge_items (user_id, name) VALUES (?, ?) ON CONFLICT(user_id, name) DO NOTHING", (user_id, item.strip()))
        conn.commit()
    finally:
        conn.close()

def update_fridge_item(fridge_id, item_id, name=None, quantity=None, category=None):
    """Update a fridge item, scoped to fridge_id. Returns True if a row was updated."""
    conn = get_conn()
    updates, vals = [], []
    if name is not None:
        updates.append("name = ?"); vals.append(name.strip())
    if quantity is not None:
        updates.append("quantity = ?"); vals.append(quantity)
    if category is not None:
        updates.append("category = ?"); vals.append(category)
    if not updates:
        row = conn.execute("SELECT 1 FROM fridge_items WHERE id = ? AND user_id = ?", (item_id, fridge_id)).fetchone()
        conn.close()
        return row is not None
    vals.extend([item_id, fridge_id])
    cur = conn.execute(f"UPDATE fridge_items SET {', '.join(updates)} WHERE id = ? AND user_id = ?", vals)
    conn.commit()
    conn.close()
    return cur.rowcount > 0

def remove_fridge_item(user_id, name):
    conn = get_conn()
    conn.execute("DELETE FROM fridge_items WHERE user_id = ? AND name = ?", (user_id, name))
    conn.commit()
    conn.close()

def remove_fridge_item_by_id(fridge_id, item_id):
    """Delete a fridge item, scoped to fridge_id. Returns True if a row was deleted."""
    conn = get_conn()
    cur = conn.execute("DELETE FROM fridge_items WHERE id = ? AND user_id = ?", (item_id, fridge_id))
    conn.commit()
    conn.close()
    return cur.rowcount > 0

def clear_fridge(user_id):
    conn = get_conn()
    conn.execute("DELETE FROM fridge_items WHERE user_id = ?", (user_id,))
    conn.commit()
    conn.close()


# ── Food Log ─────────────────────────────────────

def add_food_log_entry(log_date, user_id, description, calories, protein, fiber=0, carbs=0, fat=0, source="manual", photo_analysis="", meal_ref=""):
    conn = get_conn()
    conn.execute(
        """INSERT INTO food_log (log_date, user_id, description, calories, protein, fiber, carbs, fat, source, photo_analysis, meal_ref)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (log_date, user_id, description, calories, protein, fiber, carbs, fat, source, photo_analysis, meal_ref),
    )
    conn.commit()
    conn.close()

def get_food_log(log_date, user_id):
    conn = get_conn()
    rows = conn.execute(
        "SELECT id, description, calories, protein, fiber, carbs, fat, source, photo_analysis, meal_ref, time_logged, COALESCE(quantity, 1) as quantity FROM food_log WHERE log_date = ? AND user_id = ? ORDER BY time_logged DESC",
        (log_date, user_id),
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]

def delete_food_log_entry(user_id, entry_id):
    """Delete a food log entry owned by user_id. Returns True if a row was deleted."""
    conn = get_conn()
    cur = conn.execute("DELETE FROM food_log WHERE id = ? AND user_id = ?", (entry_id, user_id))
    conn.commit()
    conn.close()
    return cur.rowcount > 0

def food_log_entry_exists(user_id, entry_id):
    conn = get_conn()
    row = conn.execute("SELECT 1 FROM food_log WHERE id = ? AND user_id = ?", (entry_id, user_id)).fetchone()
    conn.close()
    return row is not None

def update_food_log_entry(user_id, entry_id, calories, protein, fiber=0, description=None, quantity=None):
    """Update a food log entry owned by user_id. Returns True if a row was updated."""
    sets, vals = ["calories = ?", "protein = ?", "fiber = ?"], [calories, protein, fiber]
    if description is not None:
        sets.append("description = ?"); vals.append(description)
    if quantity is not None:
        sets.append("quantity = ?"); vals.append(quantity)
    vals.extend([entry_id, user_id])
    conn = get_conn()
    cur = conn.execute(f"UPDATE food_log SET {', '.join(sets)} WHERE id = ? AND user_id = ?", vals)
    conn.commit()
    conn.close()
    return cur.rowcount > 0

def get_food_log_totals(log_date, user_id):
    conn = get_conn()
    row = conn.execute(
        "SELECT COALESCE(SUM(calories), 0) as total_cal, COALESCE(SUM(protein), 0) as total_protein, COALESCE(SUM(fiber), 0) as total_fiber FROM food_log WHERE log_date = ? AND user_id = ?",
        (log_date, user_id),
    ).fetchone()
    conn.close()
    return {"calories": row["total_cal"], "protein": row["total_protein"], "fiber": row["total_fiber"]}

def get_food_log_history(user_id, days=7, reference_date=None):
    ref = reference_date or str(date.today())
    conn = get_conn()
    rows = conn.execute(
        """SELECT log_date,
           COALESCE(SUM(calories), 0) as total_cal,
           COALESCE(SUM(protein), 0) as total_protein,
           COALESCE(SUM(fiber), 0) as total_fiber,
           COUNT(*) as entry_count
           FROM food_log
           WHERE user_id = ? AND log_date >= date(?, ? || ' days')
           GROUP BY log_date ORDER BY log_date ASC""",
        (user_id, ref, f"-{days}"),
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]

def check_food_log_for_keyword(log_date, keyword):
    conn = get_conn()
    row = conn.execute(
        "SELECT COUNT(*) as cnt FROM food_log WHERE log_date = ? AND LOWER(description) LIKE ?",
        (log_date, f"%{keyword.lower()}%"),
    ).fetchone()
    conn.close()
    return row["cnt"] > 0


# ── Quick Log History ────────────────────────────

def save_quick_log(description, calories, protein, fiber=0):
    conn = get_conn()
    conn.execute(
        """INSERT INTO quick_log_history (description, calories, protein, fiber, times_used, last_used)
           VALUES (?, ?, ?, ?, 1, datetime('now'))
           ON CONFLICT(description) DO UPDATE SET
           times_used = times_used + 1, last_used = datetime('now'),
           calories = excluded.calories, protein = excluded.protein, fiber = excluded.fiber""",
        (description.strip().lower(), calories, protein, fiber),
    )
    conn.commit()
    conn.close()

def get_frequent_quick_logs(limit=10):
    conn = get_conn()
    rows = conn.execute("SELECT description, calories, protein, fiber, times_used FROM quick_log_history ORDER BY times_used DESC, last_used DESC LIMIT ?", (limit,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]

def search_quick_logs(query):
    conn = get_conn()
    rows = conn.execute("SELECT description, calories, protein, fiber, times_used FROM quick_log_history WHERE description LIKE ? ORDER BY times_used DESC LIMIT 5", (f"%{query.lower()}%",)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


# ── Reminders ────────────────────────────────────

def log_reminder_sent(log_date, reminder_type, reminder_time):
    conn = get_conn()
    conn.execute("INSERT OR IGNORE INTO reminder_log (log_date, reminder_type, reminder_time) VALUES (?, ?, ?)", (log_date, reminder_type, reminder_time))
    conn.commit()
    conn.close()

def ack_reminder(log_date, reminder_type, reminder_time):
    conn = get_conn()
    conn.execute("INSERT OR IGNORE INTO reminder_log (log_date, reminder_type, reminder_time, acknowledged) VALUES (?, ?, ?, 0)", (log_date, reminder_type, reminder_time))
    conn.execute("UPDATE reminder_log SET acknowledged = 1, ack_at = datetime('now') WHERE log_date = ? AND reminder_type = ? AND reminder_time = ?", (log_date, reminder_type, reminder_time))
    conn.commit()
    conn.close()

def was_reminder_sent(log_date, reminder_type, reminder_time):
    conn = get_conn()
    row = conn.execute("SELECT COUNT(*) as cnt FROM reminder_log WHERE log_date = ? AND reminder_type = ? AND reminder_time = ?", (log_date, reminder_type, reminder_time)).fetchone()
    conn.close()
    return row["cnt"] > 0


# ── Meal History ─────────────────────────────────

def log_meal_to_history(dish_name, plan_date, meal_slot):
    conn = get_conn()
    conn.execute("INSERT INTO meal_history (dish_name, plan_date, meal_slot) VALUES (?, ?, ?)", (dish_name, plan_date, meal_slot))
    conn.commit()
    conn.close()

def get_recent_dishes(days=14):
    conn = get_conn()
    rows = conn.execute("SELECT DISTINCT dish_name FROM meal_history WHERE plan_date >= date('now', ? || ' days') ORDER BY plan_date DESC", (f"-{days}",)).fetchall()
    conn.close()
    return [r["dish_name"] for r in rows]


# ── Weekly Protein ───────────────────────────────

def was_weekly_protein_used(week_start, protein_type):
    conn = get_conn()
    row = conn.execute("SELECT COUNT(*) as cnt FROM weekly_protein_log WHERE week_start = ? AND protein_type = ?", (week_start, protein_type)).fetchone()
    conn.close()
    return row["cnt"] > 0

def mark_weekly_protein_used(week_start, protein_type, used_date):
    conn = get_conn()
    conn.execute("INSERT OR IGNORE INTO weekly_protein_log (week_start, protein_type, used_date) VALUES (?, ?, ?)", (week_start, protein_type, used_date))
    conn.commit()
    conn.close()


# ── Purchase Log ─────────────────────────────────

def log_purchases_bulk(items, store=""):
    conn = get_conn()
    for item in items:
        conn.execute(
            "INSERT INTO purchase_log (item_name, quantity, unit_price, store) VALUES (?, ?, ?, ?)",
            (item.get("name", "").strip().lower(), item.get("quantity", ""), item.get("price", ""), store),
        )
    conn.commit()
    conn.close()

def get_purchase_frequency(limit=20):
    conn = get_conn()
    rows = conn.execute(
        """SELECT item_name, COUNT(*) as times_bought, MAX(purchased_at) as last_bought
           FROM purchase_log GROUP BY item_name ORDER BY times_bought DESC LIMIT ?""", (limit,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


# ── Grocery ─────────────────────────────────────

def save_grocery_list(week_start, items):
    conn = get_conn()
    conn.execute("INSERT OR REPLACE INTO grocery_lists (week_start, items_json, generated_at) VALUES (?, ?, datetime('now'))", (week_start, json.dumps(items)))
    conn.commit()
    conn.close()

def get_grocery_list(week_start):
    conn = get_conn()
    row = conn.execute("SELECT items_json FROM grocery_lists WHERE week_start = ?", (week_start,)).fetchone()
    conn.close()
    return json.loads(row["items_json"]) if row else None


# ── Chat History ─────────────────────────────────

def save_chat_message(user_id, role, content, chat_date):
    conn = get_conn()
    conn.execute("INSERT INTO chat_history (user_id, role, content, chat_date) VALUES (?, ?, ?, ?)", (user_id, role, content, chat_date))
    conn.commit()
    conn.close()

def get_recent_chat(user_id, chat_date, limit=12):
    """The latest `limit` messages of the day, oldest first."""
    conn = get_conn()
    rows = conn.execute(
        "SELECT role, content FROM chat_history WHERE user_id = ? AND chat_date = ? ORDER BY id DESC LIMIT ?",
        (user_id, chat_date, limit),
    ).fetchall()
    conn.close()
    return [dict(r) for r in reversed(rows)]

def get_chat_history(user_id, chat_date, limit=20):
    conn = get_conn()
    rows = conn.execute(
        "SELECT role, content, created_at FROM chat_history WHERE user_id = ? AND chat_date = ? ORDER BY created_at ASC LIMIT ?",
        (user_id, chat_date, limit),
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


# ── Workout Log ────────────────────────────────

def get_workout(user_id, log_date):
    conn = get_conn()
    row = conn.execute(
        "SELECT * FROM workout_log WHERE user_id = ? AND log_date = ?",
        (user_id, log_date),
    ).fetchone()
    conn.close()
    return dict(row) if row else None

def get_latest_workout(user_id, before_date):
    conn = get_conn()
    row = conn.execute(
        "SELECT * FROM workout_log WHERE user_id = ? AND log_date < ? ORDER BY log_date DESC LIMIT 1",
        (user_id, before_date),
    ).fetchone()
    conn.close()
    return dict(row) if row else None

def set_workout(user_id, log_date, time="", duration_min=45, label="", calories_burned=0, source="manual"):
    conn = get_conn()
    conn.execute(
        """INSERT INTO workout_log (user_id, log_date, time, duration_min, label, calories_burned, source)
           VALUES (?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(user_id, log_date) DO UPDATE SET
           time = excluded.time, duration_min = excluded.duration_min,
           label = excluded.label, calories_burned = excluded.calories_burned,
           source = excluded.source""",
        (user_id, log_date, time, duration_min, label, calories_burned, source),
    )
    conn.commit()
    conn.close()

DRINK_KEYWORDS = ('beer', 'wine', 'cocktail', 'whiskey', 'whisky', 'vodka', 'rum', 'gin', 'tequila',
    'margarita', 'martini', 'bourbon', 'scotch', 'sake', 'champagne', 'prosecco', 'seltzer',
    'hard cider', 'mead', 'sangria', 'mojito', 'daiquiri', 'negroni', 'old fashioned',
    'manhattan', 'cosmopolitan', 'pina colada', 'alcohol', 'ale',
    'lager', 'stout', 'ipa', 'pilsner', 'malt', 'cider', 'brandy', 'cognac', 'aperol')

_DRINK_RE = None

def is_drink(text):
    """Whole-word match on DRINK_KEYWORDS (plural ok), so "kale" isn't "ale"."""
    global _DRINK_RE
    if _DRINK_RE is None:
        import re
        _DRINK_RE = re.compile(r"\b(?:" + "|".join(re.escape(k) for k in DRINK_KEYWORDS) + r")s?\b", re.I)
    return bool(_DRINK_RE.search(text or ""))

def get_drinks_range(user_id, start_date, end_date):
    conn = get_conn()
    rows = conn.execute(
        "SELECT log_date, description, calories, COALESCE(quantity, 1) as quantity FROM food_log WHERE user_id = ? AND log_date >= ? AND log_date <= ?",
        (user_id, start_date, end_date),
    ).fetchall()
    conn.close()
    drinks = {}
    for r in rows:
        if is_drink(r["description"]):
            d = r["log_date"]
            if d not in drinks:
                drinks[d] = {"count": 0, "calories": 0}
            drinks[d]["count"] += r["quantity"]
            drinks[d]["calories"] += r["calories"]
    return drinks

def get_workouts_range(user_id, start_date, end_date):
    conn = get_conn()
    rows = conn.execute(
        "SELECT log_date, calories_burned FROM workout_log WHERE user_id = ? AND log_date >= ? AND log_date <= ?",
        (user_id, start_date, end_date),
    ).fetchall()
    conn.close()
    return {r["log_date"]: r["calories_burned"] for r in rows}

def delete_workout(user_id, log_date):
    conn = get_conn()
    conn.execute("DELETE FROM workout_log WHERE user_id = ? AND log_date = ?", (user_id, log_date))
    conn.commit()
    conn.close()


# ── Users ───────────────────────────────────────

def get_workout_rows_range(user_id, start_date, end_date):
    conn = get_conn()
    rows = conn.execute(
        "SELECT log_date, label, calories_burned, source FROM workout_log WHERE user_id = ? AND log_date >= ? AND log_date <= ?",
        (user_id, start_date, end_date),
    ).fetchall()
    conn.close()
    return {r["log_date"]: dict(r) for r in rows}


# ── Daily activity (Apple Health) ───────────────

def upsert_activity(user_id, log_date, active_energy=0, steps=0):
    """Store the day's running totals. Totals only grow during a day, so keep the larger
    value: a sync that runs before the Health data catches up can't lower it."""
    conn = get_conn()
    conn.execute(
        """INSERT INTO daily_activity (user_id, log_date, active_energy, steps) VALUES (?, ?, ?, ?)
           ON CONFLICT(user_id, log_date) DO UPDATE SET
           active_energy = MAX(active_energy, excluded.active_energy),
           steps = MAX(steps, excluded.steps), updated_at = datetime('now')""",
        (user_id, log_date, int(active_energy), int(steps)),
    )
    conn.commit()
    conn.close()

def get_activity_range(user_id, start_date, end_date):
    conn = get_conn()
    rows = conn.execute(
        "SELECT log_date, active_energy, steps FROM daily_activity WHERE user_id = ? AND log_date >= ? AND log_date <= ?",
        (user_id, start_date, end_date),
    ).fetchall()
    conn.close()
    return {r["log_date"]: {"active_energy": r["active_energy"], "steps": r["steps"]} for r in rows}

def get_food_totals_range(user_id, start_date, end_date):
    """Per-day totals for days that have at least one entry."""
    conn = get_conn()
    rows = conn.execute(
        """SELECT log_date, SUM(calories) AS calories, SUM(protein) AS protein, SUM(fiber) AS fiber
           FROM food_log WHERE user_id = ? AND log_date >= ? AND log_date <= ? GROUP BY log_date""",
        (user_id, start_date, end_date),
    ).fetchall()
    conn.close()
    return {r["log_date"]: {"calories": r["calories"] or 0, "protein": r["protein"] or 0, "fiber": r["fiber"] or 0}
            for r in rows}


# ── Planned events ──────────────────────────────

def set_event(user_id, event_date, label, calories):
    conn = get_conn()
    conn.execute(
        """INSERT INTO planned_events (user_id, event_date, label, calories) VALUES (?, ?, ?, ?)
           ON CONFLICT(user_id, event_date) DO UPDATE SET label = excluded.label, calories = excluded.calories""",
        (user_id, event_date, label, int(calories)),
    )
    conn.commit()
    conn.close()

def delete_event(user_id, event_date):
    conn = get_conn()
    cur = conn.execute("DELETE FROM planned_events WHERE user_id = ? AND event_date = ?", (user_id, event_date))
    conn.commit()
    conn.close()
    return cur.rowcount > 0

def get_events_range(user_id, start_date, end_date):
    conn = get_conn()
    rows = conn.execute(
        "SELECT event_date, label, calories FROM planned_events WHERE user_id = ? AND event_date >= ? AND event_date <= ?",
        (user_id, start_date, end_date),
    ).fetchall()
    conn.close()
    return {r["event_date"]: {"label": r["label"], "calories": r["calories"]} for r in rows}

def get_usual_events(user_id):
    """[{"weekday": 0-6 (Mon=0), "label", "calories"}]"""
    user = get_user(user_id) or {}
    try:
        events = json.loads(user.get("usual_events") or "[]")
    except ValueError:
        return []
    return [e for e in events if isinstance(e, dict)]

def set_usual_events(user_id, events):
    conn = get_conn()
    conn.execute("UPDATE users SET usual_events = ?, updated_at = datetime('now') WHERE google_id = ?",
                 (json.dumps(events), user_id))
    conn.commit()
    conn.close()


# ── Recipes ─────────────────────────────────────

_RECIPE_JSON = ("ingredients", "steps", "tags")
_RECIPE_FIELDS = ("title", "source", "servings", "ingredients", "steps", "tags", "calories", "protein",
                  "fiber", "cooked_weight_g", "notes", "cook_minutes", "estimated")


def _recipe_row(r):
    d = dict(r)
    for k in _RECIPE_JSON:
        try:
            d[k] = json.loads(d.get(k) or "[]")
        except ValueError:
            d[k] = []
    return d


def _recipe_values(fields):
    return [json.dumps(fields[k]) if k in _RECIPE_JSON else fields[k] for k in fields]


def add_recipe(household_id, created_by, **fields):
    fields = {k: v for k, v in fields.items() if k in _RECIPE_FIELDS}
    conn = get_conn()
    cur = conn.execute(
        f"INSERT INTO recipes (household_id, created_by, {', '.join(fields)}) VALUES (?, ?, {', '.join('?' for _ in fields)})",
        (household_id, created_by, *_recipe_values(fields)),
    )
    conn.commit()
    conn.close()
    return cur.lastrowid


def update_recipe(household_id, recipe_id, **fields):
    fields = {k: v for k, v in fields.items() if k in _RECIPE_FIELDS}
    if not fields:
        return get_recipe(household_id, recipe_id) is not None
    conn = get_conn()
    cur = conn.execute(
        f"UPDATE recipes SET {', '.join(f'{k} = ?' for k in fields)}, updated_at = datetime('now') "
        "WHERE id = ? AND household_id = ?",
        (*_recipe_values(fields), recipe_id, household_id),
    )
    conn.commit()
    conn.close()
    return cur.rowcount > 0


def get_recipe(household_id, recipe_id):
    conn = get_conn()
    row = conn.execute("SELECT * FROM recipes WHERE id = ? AND household_id = ?", (recipe_id, household_id)).fetchone()
    conn.close()
    return _recipe_row(row) if row else None


def list_recipes(household_id):
    conn = get_conn()
    rows = conn.execute("SELECT * FROM recipes WHERE household_id = ? ORDER BY updated_at DESC, id DESC",
                        (household_id,)).fetchall()
    conn.close()
    return [_recipe_row(r) for r in rows]


def delete_recipe(household_id, recipe_id):
    conn = get_conn()
    cur = conn.execute("DELETE FROM recipes WHERE id = ? AND household_id = ?", (recipe_id, household_id))
    if cur.rowcount:
        conn.execute("DELETE FROM recipe_images WHERE recipe_id = ? AND household_id = ?", (recipe_id, household_id))
    conn.commit()
    conn.close()
    return cur.rowcount > 0


def set_recipe_image(household_id, recipe_id, kind, mime, data):
    """Store a recipe's art or photo. False if the recipe isn't in this household."""
    conn = get_conn()
    if not conn.execute("SELECT 1 FROM recipes WHERE id = ? AND household_id = ?", (recipe_id, household_id)).fetchone():
        conn.close()
        return False
    conn.execute(
        "INSERT INTO recipe_images (recipe_id, household_id, kind, mime, data) VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT(recipe_id, kind) DO UPDATE SET mime = excluded.mime, data = excluded.data, "
        "version = version + 1, updated_at = datetime('now')",
        (recipe_id, household_id, kind, mime, data))
    conn.commit()
    conn.close()
    return True


def get_recipe_image(household_id, recipe_id, kind):
    conn = get_conn()
    row = conn.execute("SELECT mime, data, version FROM recipe_images WHERE recipe_id = ? AND household_id = ? AND kind = ?",
                       (recipe_id, household_id, kind)).fetchone()
    conn.close()
    return dict(row) if row else None


def delete_recipe_image(household_id, recipe_id, kind):
    conn = get_conn()
    cur = conn.execute("DELETE FROM recipe_images WHERE recipe_id = ? AND household_id = ? AND kind = ?",
                       (recipe_id, household_id, kind))
    conn.commit()
    conn.close()
    return cur.rowcount > 0


def recipe_image_versions(household_id):
    """{recipe_id: {kind: version}} for the household's pictures (no image data)."""
    conn = get_conn()
    rows = conn.execute("SELECT recipe_id, kind, version FROM recipe_images WHERE household_id = ?",
                        (household_id,)).fetchall()
    conn.close()
    out = {}
    for r in rows:
        out.setdefault(r["recipe_id"], {})[r["kind"]] = r["version"]
    return out


def get_household_members(user_id):
    """Everyone sharing the user's fridge (household), or just the user."""
    user = get_user(user_id)
    if not user:
        return []
    if not user.get("fridge_group"):
        return [user]
    conn = get_conn()
    rows = conn.execute("SELECT * FROM users WHERE fridge_group = ? ORDER BY created_at", (user["fridge_group"],)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


# ── Meal plans ──────────────────────────────────

def save_meal_plan(household_id, week_start, plan, grocery, prep):
    conn = get_conn()
    conn.execute(
        """INSERT INTO meal_plans (household_id, week_start, plan, grocery, prep) VALUES (?, ?, ?, ?, ?)
           ON CONFLICT(household_id, week_start) DO UPDATE SET plan = excluded.plan, grocery = excluded.grocery,
           prep = excluded.prep, updated_at = datetime('now')""",
        (household_id, week_start, json.dumps(plan), json.dumps(grocery), json.dumps(prep)),
    )
    conn.commit()
    conn.close()


def delete_meal_plan(household_id, week_start):
    conn = get_conn()
    conn.execute("DELETE FROM meal_plans WHERE household_id = ? AND week_start = ?", (household_id, week_start))
    conn.commit()
    conn.close()


def get_meal_plan(household_id, week_start):
    conn = get_conn()
    row = conn.execute("SELECT * FROM meal_plans WHERE household_id = ? AND week_start = ?",
                       (household_id, week_start)).fetchone()
    conn.close()
    if not row:
        return None
    return {"week_start": row["week_start"], "plan": json.loads(row["plan"]), "grocery": json.loads(row["grocery"]),
            "prep": json.loads(row["prep"]), "updated_at": row["updated_at"]}


def set_grocery(household_id, week_start, grocery):
    conn = get_conn()
    cur = conn.execute("UPDATE meal_plans SET grocery = ?, updated_at = datetime('now') WHERE household_id = ? AND week_start = ?",
                       (json.dumps(grocery), household_id, week_start))
    conn.commit()
    conn.close()
    return cur.rowcount > 0


def get_plan_prefs(user_id):
    user = get_user(user_id) or {}
    try:
        prefs = json.loads(user.get("plan_prefs") or "{}")
    except ValueError:
        prefs = {}
    return prefs if isinstance(prefs, dict) else {}

def set_plan_prefs(user_id, prefs):
    conn = get_conn()
    conn.execute("UPDATE users SET plan_prefs = ?, updated_at = datetime('now') WHERE google_id = ?",
                 (json.dumps(prefs), user_id))
    conn.commit()
    conn.close()

def get_meal_refs(user_id, log_date):
    """meal_ref values of the day's food entries (to see which planned meals were logged)."""
    conn = get_conn()
    rows = conn.execute("SELECT meal_ref FROM food_log WHERE user_id = ? AND log_date = ? AND meal_ref != ''",
                        (user_id, log_date)).fetchall()
    conn.close()
    # One entry can carry several refs, "|"-separated (e.g. "routine:chai|slot:breakfast").
    return {ref for r in rows for ref in r["meal_ref"].split("|") if ref}


def set_meal_ref(user_id, entry_id, meal_ref):
    """Change one of the user's entries' plan link. Returns True if a row changed."""
    conn = get_conn()
    cur = conn.execute("UPDATE food_log SET meal_ref = ? WHERE id = ? AND user_id = ?", (meal_ref, entry_id, user_id))
    conn.commit()
    conn.close()
    return cur.rowcount > 0


def update_user_body(google_id, sex=None, birth_year=None, height_cm=None):
    """Set whichever of sex ('m'/'f'), birth year and height (cm) are given."""
    fields = {k: v for k, v in (("sex", sex), ("birth_year", birth_year), ("height_cm", height_cm)) if v is not None}
    if not fields:
        return
    conn = get_conn()
    conn.execute(
        f"UPDATE users SET {', '.join(f'{k} = ?' for k in fields)}, updated_at = datetime('now') WHERE google_id = ?",
        (*fields.values(), google_id),
    )
    conn.commit()
    conn.close()


def create_or_update_user(google_id, email, name, picture=""):
    conn = get_conn()
    existing = conn.execute("SELECT google_id FROM users WHERE google_id = ?", (google_id,)).fetchone()
    if existing:
        conn.execute(
            "UPDATE users SET email = ?, name = ?, picture = ?, updated_at = datetime('now') WHERE google_id = ?",
            (email, name, picture, google_id),
        )
    else:
        conn.execute(
            "INSERT INTO users (google_id, email, name, picture) VALUES (?, ?, ?, ?)",
            (google_id, email, name, picture),
        )
    conn.commit()
    conn.close()

def get_user(google_id):
    conn = get_conn()
    row = conn.execute("SELECT * FROM users WHERE google_id = ?", (google_id,)).fetchone()
    conn.close()
    if not row:
        return None
    return dict(row)

def update_user_targets(google_id, calories_max, protein_target, fiber_target, weight_target=None, tdee=None):
    conn = get_conn()
    if weight_target is not None:
        conn.execute(
            "UPDATE users SET calories_max = ?, protein_target = ?, fiber_target = ?, weight_target = ?, tdee = ?, updated_at = datetime('now') WHERE google_id = ?",
            (calories_max, protein_target, fiber_target, weight_target, tdee or 0, google_id),
        )
    else:
        conn.execute(
            "UPDATE users SET calories_max = ?, protein_target = ?, fiber_target = ?, tdee = ?, updated_at = datetime('now') WHERE google_id = ?",
            (calories_max, protein_target, fiber_target, tdee or 0, google_id),
        )
    conn.commit()
    conn.close()

def update_user_timezone(google_id, timezone):
    conn = get_conn()
    conn.execute(
        "UPDATE users SET timezone = ?, updated_at = datetime('now') WHERE google_id = ?",
        (timezone, google_id),
    )
    conn.commit()
    conn.close()


# ── Fridge Sharing ─────────────────────────────

def get_fridge_id(user_id):
    user = get_user(user_id)
    if user and user.get("fridge_group"):
        return user["fridge_group"]
    return user_id

def set_fridge_group(user_id, group_id):
    conn = get_conn()
    conn.execute("UPDATE users SET fridge_group = ?, updated_at = datetime('now') WHERE google_id = ?", (group_id, user_id))
    conn.commit()
    conn.close()

def get_fridge_group_members(group_id):
    conn = get_conn()
    rows = conn.execute("SELECT google_id, name, email, picture FROM users WHERE fridge_group = ?", (group_id,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]

def migrate_fridge_items(old_owner, new_owner):
    conn = get_conn()
    rows = conn.execute("SELECT name, quantity, category FROM fridge_items WHERE user_id = ?", (old_owner,)).fetchall()
    for r in rows:
        conn.execute(
            "INSERT INTO fridge_items (user_id, name, quantity, category) VALUES (?, ?, ?, ?) ON CONFLICT(user_id, name) DO NOTHING",
            (new_owner, r["name"], r["quantity"], r["category"]),
        )
    conn.execute("DELETE FROM fridge_items WHERE user_id = ?", (old_owner,))
    conn.commit()
    conn.close()


# ── Vacation ────────────────────────────────────

def set_vacation(user_id, log_date):
    conn = get_conn()
    conn.execute(
        "INSERT OR IGNORE INTO vacation_days (user_id, log_date) VALUES (?, ?)",
        (user_id, log_date),
    )
    conn.commit()
    conn.close()

def unset_vacation(user_id, log_date):
    conn = get_conn()
    conn.execute(
        "DELETE FROM vacation_days WHERE user_id = ? AND log_date = ?",
        (user_id, log_date),
    )
    conn.commit()
    conn.close()

def is_vacation(user_id, log_date):
    conn = get_conn()
    row = conn.execute(
        "SELECT 1 FROM vacation_days WHERE user_id = ? AND log_date = ?",
        (user_id, log_date),
    ).fetchone()
    conn.close()
    return row is not None

def get_vacation_range(user_id, start_date, end_date):
    conn = get_conn()
    rows = conn.execute(
        "SELECT log_date FROM vacation_days WHERE user_id = ? AND log_date >= ? AND log_date <= ?",
        (user_id, start_date, end_date),
    ).fetchall()
    conn.close()
    return {r["log_date"] for r in rows}


# ── Weight Tracking ────────────────────────────────

def log_weight(user_id, log_date, weight):
    conn = get_conn()
    conn.execute(
        "INSERT INTO weight_log (user_id, log_date, weight) VALUES (?, ?, ?) "
        "ON CONFLICT(user_id, log_date) DO UPDATE SET weight = excluded.weight",
        (user_id, log_date, weight),
    )
    conn.commit()
    conn.close()

def get_weight(user_id, log_date):
    conn = get_conn()
    row = conn.execute(
        "SELECT weight FROM weight_log WHERE user_id = ? AND log_date = ?",
        (user_id, log_date),
    ).fetchone()
    conn.close()
    return row["weight"] if row else None

def get_weight_range(user_id, start_date, end_date):
    conn = get_conn()
    rows = conn.execute(
        "SELECT log_date, weight FROM weight_log WHERE user_id = ? AND log_date >= ? AND log_date <= ? ORDER BY log_date",
        (user_id, start_date, end_date),
    ).fetchall()
    conn.close()
    return [{"log_date": r["log_date"], "weight": r["weight"]} for r in rows]

def get_latest_weight(user_id):
    conn = get_conn()
    row = conn.execute(
        "SELECT log_date, weight FROM weight_log WHERE user_id = ? ORDER BY log_date DESC LIMIT 1",
        (user_id,),
    ).fetchone()
    conn.close()
    return {"log_date": row["log_date"], "weight": row["weight"]} if row else None

def delete_weight(user_id, log_date):
    conn = get_conn()
    conn.execute("DELETE FROM weight_log WHERE user_id = ? AND log_date = ?", (user_id, log_date))
    conn.commit()
    conn.close()


# ── Claude API usage ──

def add_api_usage(row):
    conn = get_conn()
    conn.execute(
        "INSERT INTO api_usage (user_id, purpose, model, input_tokens, output_tokens, cache_write_tokens, "
        "cache_read_tokens, cost, stop_reason) VALUES (:user_id, :purpose, :model, :input_tokens, :output_tokens, "
        ":cache_write_tokens, :cache_read_tokens, :cost, :stop_reason)", row)
    conn.commit()
    conn.close()

def get_api_usage(user_id, days=30):
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM api_usage WHERE user_id = ? AND created_at >= datetime('now', ?) ORDER BY id",
        (user_id, f"-{int(days)} days"),
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


# ── Food photos (not recipes) ──

def set_food_image(household_id, name_key, label, mime, data):
    conn = get_conn()
    conn.execute(
        "INSERT INTO food_images (household_id, name_key, label, mime, data) VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT(household_id, name_key) DO UPDATE SET label = excluded.label, mime = excluded.mime, "
        "data = excluded.data, version = version + 1, updated_at = datetime('now')",
        (household_id, name_key, label, mime, data))
    conn.commit()
    conn.close()

def get_food_image(household_id, name_key):
    conn = get_conn()
    row = conn.execute("SELECT label, mime, data, version FROM food_images WHERE household_id = ? AND name_key = ?",
                       (household_id, name_key)).fetchone()
    conn.close()
    return dict(row) if row else None

def delete_food_image(household_id, name_key):
    conn = get_conn()
    cur = conn.execute("DELETE FROM food_images WHERE household_id = ? AND name_key = ?", (household_id, name_key))
    conn.commit()
    conn.close()
    return cur.rowcount > 0

def food_image_index(household_id):
    """{name_key: (label, version)} for the household's food photos (no image data)."""
    conn = get_conn()
    rows = conn.execute("SELECT name_key, label, version FROM food_images WHERE household_id = ?",
                        (household_id,)).fetchall()
    conn.close()
    return {r["name_key"]: (r["label"], r["version"]) for r in rows}


# ── Day status (is a past day's log complete?) ──

def set_day_status(user_id, log_date, status):
    """status 'complete' or 'untracked'; None clears it."""
    conn = get_conn()
    if status:
        conn.execute("INSERT INTO day_status (user_id, log_date, status) VALUES (?, ?, ?) "
                     "ON CONFLICT(user_id, log_date) DO UPDATE SET status = excluded.status", (user_id, log_date, status))
    else:
        conn.execute("DELETE FROM day_status WHERE user_id = ? AND log_date = ?", (user_id, log_date))
    conn.commit()
    conn.close()

def get_day_status_range(user_id, start_date, end_date):
    conn = get_conn()
    rows = conn.execute("SELECT log_date, status FROM day_status WHERE user_id = ? AND log_date >= ? AND log_date <= ?",
                        (user_id, start_date, end_date)).fetchall()
    conn.close()
    return {r["log_date"]: r["status"] for r in rows}

def get_meals_logged_range(user_id, start_date, end_date):
    """{date: set of meals with food logged for them} from the entries' plan links
    (slot:<meal> or recipe:<id>:<meal>). Days with no linked entry are left out."""
    conn = get_conn()
    rows = conn.execute("SELECT log_date, meal_ref FROM food_log WHERE user_id = ? AND log_date >= ? AND log_date <= ? "
                        "AND meal_ref != ''", (user_id, start_date, end_date)).fetchall()
    conn.close()
    out = {}
    for r in rows:
        meals = out.setdefault(r["log_date"], set())
        for ref in r["meal_ref"].split("|"):
            parts = ref.split(":")
            if parts[0] == "slot" and len(parts) == 2:
                meals.add(parts[1])
            elif parts[0] == "recipe" and len(parts) == 3:
                meals.add(parts[2])
    return out
