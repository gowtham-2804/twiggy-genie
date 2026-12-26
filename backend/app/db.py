"""
Twiggy Commerce backend — database layer.

Uses SQLite (stdlib only) so the whole project is self-contained and the schema
is explicit and inspectable.  The same DB file is used by the REST API, the
MCP server and the eval script.

All tables are created here and seeded from the dataset on first run.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from pathlib import Path
from typing import Any, Iterable

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
DB_PATH = Path(os.environ.get("TWIGGY_DB", str(Path(__file__).resolve().parent.parent / "twiggy.db")))

_local = threading.local()


def get_conn() -> sqlite3.Connection:
    """Return a per-thread SQLite connection with row access by name."""
    conn = getattr(_local, "conn", None)
    if conn is None:
        conn = sqlite3.connect(str(DB_PATH))
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        _local.conn = conn
    return conn


SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id            TEXT PRIMARY KEY,
    email         TEXT UNIQUE NOT NULL,
    name          TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    diet          TEXT NOT NULL,             -- veg | egggetarian | nonveg | jain
    allergens     TEXT NOT NULL DEFAULT '[]',-- JSON list
    city          TEXT NOT NULL,
    address       TEXT NOT NULL DEFAULT '',
    default_budget INTEGER NOT NULL DEFAULT 2000,
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tokens (
    token      TEXT PRIMARY KEY,
    user_id    TEXT NOT NULL REFERENCES users(id),
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS restaurants (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    city        TEXT NOT NULL,
    cuisine     TEXT NOT NULL,
    description TEXT NOT NULL,
    lat         REAL NOT NULL,
    lng         REAL NOT NULL,
    rating      REAL NOT NULL,
    open_hours  TEXT NOT NULL,
    is_open     INTEGER NOT NULL DEFAULT 1,
    price_band  INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS dishes (
    id            TEXT PRIMARY KEY,
    restaurant_id TEXT NOT NULL REFERENCES restaurants(id),
    name          TEXT NOT NULL,
    veg_type      TEXT NOT NULL,             -- veg | egg | nonveg
    jain_friendly INTEGER NOT NULL DEFAULT 0,
    spice_level   INTEGER NOT NULL DEFAULT 1,
    allergens     TEXT NOT NULL DEFAULT '[]', -- JSON list
    price         INTEGER NOT NULL,
    prep_minutes  INTEGER NOT NULL,
    rating        REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_dishes_restaurant ON dishes(restaurant_id);
CREATE INDEX IF NOT EXISTS idx_dishes_city_cuisine ON restaurants(city, cuisine);

CREATE TABLE IF NOT EXISTS carts (
    id           TEXT PRIMARY KEY,
    user_id      TEXT NOT NULL REFERENCES users(id),
    restaurant_id TEXT NOT NULL REFERENCES restaurants(id),
    status       TEXT NOT NULL DEFAULT 'active',  -- active | converted
    created_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_carts_user ON carts(user_id, status);

CREATE TABLE IF NOT EXISTS cart_items (
    id         TEXT PRIMARY KEY,
    cart_id    TEXT NOT NULL REFERENCES carts(id) ON DELETE CASCADE,
    dish_id    TEXT NOT NULL REFERENCES dishes(id),
    quantity   INTEGER NOT NULL DEFAULT 1,
    added_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cart_items_cart ON cart_items(cart_id);

CREATE TABLE IF NOT EXISTS orders (
    id               TEXT PRIMARY KEY,
    user_id          TEXT NOT NULL REFERENCES users(id),
    cart_id          TEXT NOT NULL,
    restaurant_id    TEXT NOT NULL,
    status           TEXT NOT NULL,   -- PLACED | ACCEPTED | PREPARING | OUT_FOR_DELIVERY | DELIVERED | CANCELLED
    total            INTEGER NOT NULL,
    item_count       INTEGER NOT NULL,
    delivery_address TEXT NOT NULL,
    eta_minutes      INTEGER NOT NULL,
    placed_at        TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_orders_user ON orders(user_id);

CREATE TABLE IF NOT EXISTS confirmations (
    confirmation_id TEXT PRIMARY KEY,
    order_id        TEXT REFERENCES orders(id),
    user_id         TEXT NOT NULL REFERENCES users(id),
    cart_id         TEXT NOT NULL,
    total           INTEGER NOT NULL,
    snapshot        TEXT NOT NULL,    -- JSON of cart snapshot at preview time
    expires_at      TEXT NOT NULL,
    used            INTEGER NOT NULL DEFAULT 0,
    created_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_conf_user ON confirmations(user_id);
"""


def init_db(reset: bool = False) -> None:
    """Create tables and seed data if empty."""
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    if reset and DB_PATH.exists():
        DB_PATH.unlink()
    conn = get_conn()
    conn.executescript(SCHEMA)
    conn.commit()
    seed_if_empty(conn)


def _now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat()


def seed_if_empty(conn: sqlite3.Connection) -> None:
    row = conn.execute("SELECT COUNT(*) AS c FROM restaurants").fetchone()
    if row["c"]:
        return
    restaurants = json.loads((DATA_DIR / "restaurants.json").read_text())
    dishes = json.loads((DATA_DIR / "dishes.json").read_text())

    conn.executemany(
        "INSERT INTO restaurants (id,name,city,cuisine,description,lat,lng,rating,open_hours,is_open,price_band)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        [
            (
                r["id"], r["name"], r["city"], r["cuisine"], r["description"],
                r["lat"], r["lng"], r["rating"], r["open_hours"],
                1 if r["is_open"] else 0, r["price_band"],
            )
            for r in restaurants
        ],
    )
    conn.executemany(
        "INSERT INTO dishes (id,restaurant_id,name,veg_type,jain_friendly,spice_level,allergens,price,prep_minutes,rating)"
        " VALUES (?,?,?,?,?,?,?,?,?,?)",
        [
            (
                d["id"], d["restaurant_id"], d["name"], d["veg_type"],
                1 if d.get("jain_friendly") else 0, d.get("spice_level", 1),
                json.dumps(d.get("allergens", [])), d["price"],
                d.get("prep_minutes", 20), d.get("rating", 4.0),
            )
            for d in dishes
        ],
    )
    conn.commit()


def rows_to_dicts(rows: Iterable[sqlite3.Row]) -> list[dict[str, Any]]:
    return [dict(r) for r in rows]
