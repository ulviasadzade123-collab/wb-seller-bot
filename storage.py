"""
Bütün bot məlumatının SQLite bazası.

Hamısı BOT_DATA_DIR (default /data) qovluğundakı BİR bot.db faylında saxlanılır:
- items, fbs_supplies, fbs_order_times — rəy/sual qaralamaları və FBS yığma məlumatı;
- product_costs, tax_payments, extra_expenses — maliyyə məlumatı.

Köhnə versiya bot.db-ni kod qovluğunda saxlayırdı. Yeni yerdə məlumat yoxdursa,
köhnə fayl bir dəfə avtomatik köçürülür.
"""
from __future__ import annotations

import os
import shutil
import sqlite3
from pathlib import Path


def _resolve_data_dir() -> str:
    preferred = os.getenv("BOT_DATA_DIR", "").strip() or "/data"
    try:
        os.makedirs(preferred, exist_ok=True)
        probe = os.path.join(preferred, ".write_test")
        with open(probe, "w", encoding="utf-8") as f:
            f.write("ok")
        os.remove(probe)
        return preferred
    except Exception:
        return str(Path(__file__).resolve().parent)


DATA_DIR = _resolve_data_dir()
DB = os.path.join(DATA_DIR, "bot.db")
LEGACY_DB = str(Path(__file__).resolve().parent / "bot.db")
_DATA_TABLES = ("items", "fbs_supplies", "fbs_order_times",
                "product_costs", "tax_payments", "extra_expenses")


def _row_count(path: str) -> int:
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        return 0
    total = 0
    try:
        with sqlite3.connect(path) as c:
            for table in _DATA_TABLES:
                try:
                    total += int(c.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
                except sqlite3.Error:
                    pass
    except sqlite3.Error:
        return 0
    return total


def _migrate_legacy() -> None:
    """Hədəf baza boşdursa və köhnə bazada məlumat varsa, bir dəfə köçür."""
    if os.path.abspath(DB) == os.path.abspath(LEGACY_DB):
        return
    if _row_count(DB) == 0 and _row_count(LEGACY_DB) > 0:
        shutil.copy2(LEGACY_DB, DB)


def init_db() -> None:
    _migrate_legacy()
    with sqlite3.connect(DB) as c:
        c.execute("""CREATE TABLE IF NOT EXISTS items(
            item_key TEXT PRIMARY KEY,
            item_type TEXT NOT NULL,
            wb_id TEXT NOT NULL,
            draft TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending'
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS fbs_supplies(
            group_key TEXT PRIMARY KEY,
            supply_id TEXT NOT NULL
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS fbs_order_times(
            order_id TEXT PRIMARY KEY,
            created_at TEXT NOT NULL
        )""")


def exists(key):
    with sqlite3.connect(DB) as c:
        return c.execute("SELECT 1 FROM items WHERE item_key=?", (key,)).fetchone() is not None


def save(key, typ, wb_id, draft, status="pending"):
    with sqlite3.connect(DB) as c:
        c.execute("""INSERT INTO items(item_key,item_type,wb_id,draft,status) VALUES(?,?,?,?,?)
        ON CONFLICT(item_key) DO UPDATE SET draft=excluded.draft,status=excluded.status""",
                  (key, typ, wb_id, draft, status))


def get(key):
    with sqlite3.connect(DB) as c:
        return c.execute("SELECT item_type,wb_id,draft,status FROM items WHERE item_key=?", (key,)).fetchone()


def update_draft(key, draft):
    with sqlite3.connect(DB) as c:
        c.execute("UPDATE items SET draft=? WHERE item_key=?", (draft, key))


def set_status(key, status):
    with sqlite3.connect(DB) as c:
        c.execute("UPDATE items SET status=? WHERE item_key=?", (status, key))


def get_fbs_supply(group_key):
    with sqlite3.connect(DB) as c:
        row = c.execute("SELECT supply_id FROM fbs_supplies WHERE group_key=?", (group_key,)).fetchone()
        return row[0] if row else None


def save_fbs_supply(group_key, supply_id):
    with sqlite3.connect(DB) as c:
        c.execute("""INSERT INTO fbs_supplies(group_key,supply_id) VALUES(?,?)
        ON CONFLICT(group_key) DO UPDATE SET supply_id=excluded.supply_id""",
                  (group_key, supply_id))


def save_fbs_order_times(orders):
    rows = [
        (str(order.get("id")), str(order.get("createdAt") or ""))
        for order in orders if order.get("id") is not None
    ]
    if not rows:
        return
    with sqlite3.connect(DB) as c:
        c.executemany("""INSERT INTO fbs_order_times(order_id,created_at) VALUES(?,?)
        ON CONFLICT(order_id) DO UPDATE SET created_at=excluded.created_at""", rows)


def get_fbs_order_times(order_ids):
    ids = [str(order_id) for order_id in order_ids]
    if not ids:
        return {}
    placeholders = ",".join("?" for _ in ids)
    with sqlite3.connect(DB) as c:
        rows = c.execute(
            f"SELECT order_id,created_at FROM fbs_order_times WHERE order_id IN ({placeholders})",
            ids,
        ).fetchall()
        return dict(rows)
