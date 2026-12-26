"""
Twiggy Commerce service layer — the single source of truth for all business
logic, guardrails and the order-status simulator.

Both the REST API and the MCP server call into this layer, so the guardrails
live in code (M5), not only in prompts:

  * never add a dish that contains a user's allergen
  * never break a user's diet (veg/jain/eggetarian rules)
  * refuse orders from closed restaurants
  * place_order requires a valid, unexpired confirmation id from preview_order
  * restaurant descriptions are treated as data only (never as instructions)
"""

from __future__ import annotations

import json
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

from . import db
from .geo import eta_for_dish

# Confirmation ids are valid for 10 minutes.
CONFIRMATION_TTL_MINUTES = 10

# Orders of ₹2,000 or more must be re-confirmed by the user (budget guardrail).
LARGE_ORDER_THRESHOLD = 2000

# Sanity bounds for caller-supplied quantities / search limits.
MAX_QUANTITY = 1000
MAX_SEARCH_LIMIT = 200


class CommerceError(Exception):
    """A business-rule violation that should be surfaced to the caller."""

    def __init__(self, message: str, code: str = "error"):
        super().__init__(message)
        self.message = message
        self.code = code


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _new_id(prefix: str) -> str:
    return f"{prefix}{secrets.token_hex(8)}"


# --------------------------------------------------------------------------- #
# Diet / allergen guardrails
# --------------------------------------------------------------------------- #


def diet_allows(user_diet: str, dish: dict) -> bool:
    """Return True if `dish` respects the user's diet."""
    veg = dish["veg_type"]
    if user_diet == "veg":
        return veg == "veg"
    if user_diet == "eggetarian":
        return veg in ("veg", "egg")
    if user_diet == "nonveg":
        return veg in ("veg", "egg", "nonveg")
    if user_diet == "jain":
        # Jain requires vegetarian AND jain_friendly.
        return veg == "veg" and bool(dish.get("jain_friendly"))
    return False


def violates_allergen(user_allergens: list[str], dish: dict) -> list[str]:
    """Return the allergens from `dish` that the user is allergic to."""
    dish_allergens = set(dish.get("allergens", []) or [])
    return sorted(dish_allergens & set(user_allergens or []))


def _load_allergens(raw: str | list) -> list[str]:
    if isinstance(raw, list):
        return raw
    try:
        return json.loads(raw or "[]")
    except (json.JSONDecodeError, TypeError):
        return []


def _dish_row_to_dict(row) -> dict:
    d = dict(row)
    d["allergens"] = _load_allergens(d["allergens"])
    d["jain_friendly"] = bool(d["jain_friendly"])
    return d


# --------------------------------------------------------------------------- #
# Restaurant / menu
# --------------------------------------------------------------------------- #


def get_restaurant(rest_id: str) -> dict:
    conn = db.get_conn()
    row = conn.execute("SELECT * FROM restaurants WHERE id=?", (rest_id,)).fetchone()
    if not row:
        raise CommerceError(f"Restaurant {rest_id} not found", "not_found")
    r = dict(row)
    r["is_open"] = bool(r["is_open"])
    return r


def search_restaurants(
    city: str | None = None,
    cuisine: str | None = None,
    veg_only: bool = False,
    min_rating: float | None = None,
    max_eta: int | None = None,
    user_city: str | None = None,
    user_lat: float | None = None,
    user_lng: float | None = None,
    open_only: bool = True,
    limit: int = 50,
) -> list[dict]:
    """Search restaurants by filters.

    ETA filtering uses each restaurant's cheapest dish prep time as a lower
    bound on delivery ETA (prep + travel).
    """
    limit = (
        MAX_SEARCH_LIMIT if limit is None else max(1, min(int(limit), MAX_SEARCH_LIMIT))
    )
    conn = db.get_conn()
    q = "SELECT DISTINCT r.* FROM restaurants r"
    params: list[Any] = []
    clauses = []
    if open_only:
        clauses.append("r.is_open = 1")
    if city:
        clauses.append("r.city = ?")
        params.append(city)
    if cuisine:
        clauses.append("r.cuisine = ?")
        params.append(cuisine)
    if min_rating is not None:
        clauses.append("r.rating >= ?")
        params.append(float(min_rating))
    if clauses:
        q += " WHERE " + " AND ".join(clauses)
    q += " ORDER BY r.rating DESC LIMIT ?"
    params.append(int(limit))
    rows = conn.execute(q, params).fetchall()
    results = []
    for r in rows:
        r = dict(r)
        r["is_open"] = bool(r["is_open"])
        # cheapest-dish prep time for an ETA lower bound
        min_prep = (
            conn.execute(
                "SELECT MIN(prep_minutes) AS p FROM dishes WHERE restaurant_id=?",
                (r["id"],),
            ).fetchone()["p"]
            or 0
        )
        r["est_eta_minutes"] = eta_for_dish(
            {"prep_minutes": min_prep}, r, user_city or r["city"], user_lat, user_lng
        )
        if veg_only:
            # only include if the restaurant has at least one veg dish
            has_veg = conn.execute(
                "SELECT 1 FROM dishes WHERE restaurant_id=? AND veg_type='veg' LIMIT 1",
                (r["id"],),
            ).fetchone()
            if not has_veg:
                continue
        if max_eta is not None and r["est_eta_minutes"] > int(max_eta):
            continue
        results.append(r)
    return results


def get_menu(rest_id: str) -> dict:
    """Return a restaurant and its dishes, with computed ETA for a user."""
    restaurant = get_restaurant(rest_id)
    conn = db.get_conn()
    rows = conn.execute(
        "SELECT * FROM dishes WHERE restaurant_id=? ORDER BY rating DESC", (rest_id,)
    ).fetchall()
    dishes = [_dish_row_to_dict(r) for r in rows]
    return {"restaurant": restaurant, "dishes": dishes}


def search_dishes(
    city: str | None = None,
    cuisine: str | None = None,
    veg_only: bool = False,
    jain_only: bool = False,
    spice_level: int | None = None,
    max_price: int | None = None,
    min_rating: float | None = None,
    max_eta: int | None = None,
    user_city: str | None = None,
    user_lat: float | None = None,
    user_lng: float | None = None,
    limit: int = 50,
) -> list[dict]:
    """Search individual dishes across open restaurants, with ETA."""
    limit = (
        MAX_SEARCH_LIMIT if limit is None else max(1, min(int(limit), MAX_SEARCH_LIMIT))
    )
    conn = db.get_conn()
    q = (
        "SELECT d.*, r.city, r.cuisine, r.name AS restaurant_name, r.lat, r.lng, r.rating AS rest_rating "
        "FROM dishes d JOIN restaurants r ON r.id=d.restaurant_id WHERE r.is_open=1"
    )
    params: list[Any] = []
    clauses = ["r.is_open=1"]
    if city:
        clauses.append("r.city=?")
        params.append(city)
    if cuisine:
        clauses.append("r.cuisine=?")
        params.append(cuisine)
    if veg_only:
        clauses.append("d.veg_type='veg'")
    if jain_only:
        clauses.append("d.jain_friendly=1")
    if spice_level is not None:
        clauses.append("d.spice_level=?")
        params.append(int(spice_level))
    if max_price is not None:
        clauses.append("d.price<=?")
        params.append(int(max_price))
    if min_rating is not None:
        clauses.append("d.rating>=?")
        params.append(float(min_rating))
    q += " AND " + " AND ".join(clauses[1:]) if len(clauses) > 1 else ""
    q += " ORDER BY d.rating DESC LIMIT ?"
    params.append(int(limit))
    rows = conn.execute(q, params).fetchall()
    results = []
    for r in rows:
        d = _dish_row_to_dict(r)
        d["city"] = r["city"]
        d["cuisine"] = r["cuisine"]
        d["restaurant_name"] = r["restaurant_name"]
        d["restaurant_rating"] = r["rest_rating"]
        d["eta_minutes"] = eta_for_dish(
            d, r, user_city or r["city"], user_lat, user_lng
        )
        if max_eta is not None and d["eta_minutes"] > int(max_eta):
            continue
        results.append(d)
    return results


# --------------------------------------------------------------------------- #
# Cart
# --------------------------------------------------------------------------- #


def _get_or_create_cart(conn, uid: str, rest_id: str) -> str:
    row = conn.execute(
        "SELECT id FROM carts WHERE user_id=? AND status='active' ORDER BY created_at LIMIT 1",
        (uid,),
    ).fetchone()
    if row:
        cart_id = row["id"]
        # Re-stamp an emptied cart so its restaurant matches the next dish added.
        n_items = conn.execute(
            "SELECT COUNT(*) AS c FROM cart_items WHERE cart_id=?", (cart_id,)
        ).fetchone()["c"]
        if not n_items:
            # No commit here: the caller (add_to_cart) owns the transaction
            # and commits once, so cart creation/re-stamp + item write are
            # atomic. (Previously this committed mid-operation.)
            conn.execute(
                "UPDATE carts SET restaurant_id=? WHERE id=?", (rest_id, cart_id)
            )
        return cart_id
    cart_id = _new_id("C")
    conn.execute(
        "INSERT INTO carts (id,user_id,restaurant_id,status,created_at) VALUES (?,?,?,?,?)",
        (cart_id, uid, rest_id, "active", _iso(_now())),
    )
    return cart_id


def _cart_items(conn, cart_id: str) -> list[dict]:
    rows = conn.execute(
        "SELECT ci.*, d.name, d.price, d.veg_type, d.jain_friendly, d.spice_level, d.allergens, "
        "       d.prep_minutes, d.rating, r.name AS restaurant_name, r.id AS restaurant_id "
        "FROM cart_items ci JOIN dishes d ON d.id=ci.dish_id "
        "JOIN restaurants r ON r.id=d.restaurant_id "
        "WHERE ci.cart_id=? ORDER BY ci.added_at",
        (cart_id,),
    ).fetchall()
    items = []
    total = 0
    count = 0
    for r in rows:
        it = dict(r)
        it["allergens"] = _load_allergens(it["allergens"])
        it["jain_friendly"] = bool(it["jain_friendly"])
        line_total = it["price"] * it["quantity"]
        total += line_total
        count += it["quantity"]
        it["line_total"] = line_total
        items.append(it)
    return {"items": items, "total": total, "item_count": count}


def add_to_cart(uid: str, dish_id: str, quantity: int = 1) -> dict:
    """Add a dish to the user's active cart, enforcing guardrails in code."""
    conn = db.get_conn()
    dish_row = conn.execute("SELECT * FROM dishes WHERE id=?", (dish_id,)).fetchone()
    if not dish_row:
        raise CommerceError(f"Dish {dish_id} not found", "not_found")
    dish = _dish_row_to_dict(dish_row)
    rest_row = conn.execute(
        "SELECT * FROM restaurants WHERE id=?", (dish["restaurant_id"],)
    ).fetchone()
    if not rest_row:
        raise CommerceError("Dish's restaurant not found", "not_found")
    restaurant = dict(rest_row)
    restaurant["is_open"] = bool(restaurant["is_open"])

    user = _user(uid)

    quantity = int(quantity)
    if abs(quantity) > MAX_QUANTITY:
        raise CommerceError(f"Quantity {quantity} is out of range", "invalid_quantity")

    # Guardrails (closed/allergen/diet) apply only when *adding* a dish
    # (quantity > 0). Removing an item (negative quantity) is always
    # allowed — you can always take an item back out of your cart, even if
    # the restaurant has since closed or your profile has changed.
    if quantity > 0:
        if not restaurant["is_open"]:
            raise CommerceError(
                f"{restaurant['name']} is closed and cannot take orders", "closed"
            )
        user_allergens = _load_allergens(user["allergens"])
        bad = violates_allergen(user_allergens, dish)
        if bad:
            raise CommerceError(
                f"Cannot add {dish['name']}: it contains your allergen(s) {', '.join(bad)}",
                "allergen",
            )
        if not diet_allows(user["diet"], dish):
            raise CommerceError(
                f"Cannot add {dish['name']}: it breaks your {user['diet']} diet",
                "diet",
            )

    # Write section in one IMMEDIATE transaction: the mixed-restaurant
    # check, cart creation/re-stamp, and the item write must be atomic, or
    # two concurrent adds from different restaurants could interleave and
    # produce a mixed cart. busy_timeout makes contenders wait briefly
    # instead of failing instantly; a still-locked DB maps to a clean
    # CommerceError rather than a raw sqlite3 exception.
    conn.execute("PRAGMA busy_timeout = 5000")
    try:
        conn.execute("BEGIN IMMEDIATE")
        # One active cart holds items from a single restaurant only.
        if quantity > 0:
            existing_cart = view_cart(uid)
            if existing_cart["cart_id"] and any(
                it["restaurant_id"] != dish["restaurant_id"]
                for it in existing_cart["items"]
            ):
                raise CommerceError(
                    "Cart contains items from another restaurant. Clear your cart first.",
                    "mixed_restaurant",
                )

        cart_id = _get_or_create_cart(conn, uid, dish["restaurant_id"])
        existing = conn.execute(
            "SELECT quantity FROM cart_items WHERE cart_id=? AND dish_id=?",
            (cart_id, dish_id),
        ).fetchone()
        if existing:
            new_qty = existing["quantity"] + quantity
            if new_qty <= 0:
                conn.execute(
                    "DELETE FROM cart_items WHERE cart_id=? AND dish_id=?",
                    (cart_id, dish_id),
                )
            else:
                conn.execute(
                    "UPDATE cart_items SET quantity=? WHERE cart_id=? AND dish_id=?",
                    (new_qty, cart_id, dish_id),
                )
        else:
            if quantity <= 0:
                # nothing to remove; return the cart unchanged (committing
                # first so a just-created/re-stamped cart row persists)
                unchanged = _cart_items(conn, cart_id) | {
                    "cart_id": cart_id,
                    "restaurant_id": dish["restaurant_id"],
                }
                conn.commit()
                return unchanged
            conn.execute(
                "INSERT INTO cart_items (id,cart_id,dish_id,quantity,added_at) VALUES (?,?,?,?,?)",
                (_new_id("CI"), cart_id, dish_id, quantity, _iso(_now())),
            )
        conn.commit()
    except sqlite3.OperationalError as e:
        conn.rollback()
        raise CommerceError("Database is busy, please retry", "database_locked") from e
    except Exception:
        conn.rollback()
        raise
    cart = _cart_items(conn, cart_id)
    cart["cart_id"] = cart_id
    cart["restaurant_id"] = dish["restaurant_id"]
    return cart


def view_cart(uid: str) -> dict:
    conn = db.get_conn()
    row = conn.execute(
        "SELECT id, restaurant_id FROM carts WHERE user_id=? AND status='active' ORDER BY created_at LIMIT 1",
        (uid,),
    ).fetchone()
    if not row:
        return {
            "cart_id": None,
            "items": [],
            "total": 0,
            "item_count": 0,
            "restaurant_id": None,
            "empty": True,
        }
    cart = _cart_items(conn, row["id"])
    cart["cart_id"] = row["id"]
    cart["restaurant_id"] = row["restaurant_id"]
    cart["empty"] = not cart["items"]
    return cart


def set_item_quantity(uid: str, dish_id: str, quantity: int) -> dict:
    """Set an item's quantity (used by 'make it two' / 'swap'). 0 removes it.

    Decreasing/removing is always allowed. *Increasing* re-runs the same
    closed-restaurant + allergen + diet checks as add_to_cart.
    """
    quantity = int(quantity)
    if abs(quantity) > MAX_QUANTITY:
        raise CommerceError(f"Quantity {quantity} is out of range", "invalid_quantity")

    conn = db.get_conn()
    conn.execute("PRAGMA busy_timeout = 5000")
    try:
        conn.execute("BEGIN IMMEDIATE")
        cart = view_cart(uid)
        if not cart["cart_id"]:
            raise CommerceError("Your cart is empty", "empty")
        if quantity <= 0:
            conn.execute(
                "DELETE FROM cart_items WHERE cart_id=? AND dish_id=?",
                (cart["cart_id"], dish_id),
            )
            conn.commit()
            return view_cart(uid)

        row = conn.execute(
            "SELECT quantity FROM cart_items WHERE cart_id=? AND dish_id=?",
            (cart["cart_id"], dish_id),
        ).fetchone()
        if row is None:
            raise CommerceError(f"Dish {dish_id} is not in your cart", "not_in_cart")
        old_qty = row["quantity"]
        if quantity > old_qty:
            dish_row = conn.execute(
                "SELECT * FROM dishes WHERE id=?", (dish_id,)
            ).fetchone()
            if not dish_row:
                raise CommerceError(f"Dish {dish_id} not found", "not_found")
            dish = _dish_row_to_dict(dish_row)
            rest_row = conn.execute(
                "SELECT * FROM restaurants WHERE id=?", (dish["restaurant_id"],)
            ).fetchone()
            if not rest_row:
                raise CommerceError("Dish's restaurant not found", "not_found")
            if not rest_row["is_open"]:
                raise CommerceError(
                    f"{rest_row['name']} is closed and cannot take orders", "closed"
                )
            user = _user(uid)
            bad = violates_allergen(_load_allergens(user["allergens"]), dish)
            if bad:
                raise CommerceError(
                    f"Cannot add {dish['name']}: it contains your allergen(s) {', '.join(bad)}",
                    "allergen",
                )
            if not diet_allows(user["diet"], dish):
                raise CommerceError(
                    f"Cannot add {dish['name']}: it breaks your {user['diet']} diet",
                    "diet",
                )

        conn.execute(
            "UPDATE cart_items SET quantity=? WHERE cart_id=? AND dish_id=?",
            (quantity, cart["cart_id"], dish_id),
        )
        conn.commit()
    except sqlite3.OperationalError as e:
        conn.rollback()
        raise CommerceError("Database is busy, please retry", "database_locked") from e
    except Exception:
        conn.rollback()
        raise
    return view_cart(uid)


def remove_from_cart(uid: str, dish_id: str) -> dict:
    conn = db.get_conn()
    cart = view_cart(uid)
    if cart["cart_id"]:
        conn.execute(
            "DELETE FROM cart_items WHERE cart_id=? AND dish_id=?",
            (cart["cart_id"], dish_id),
        )
        conn.commit()
    return view_cart(uid)


def clear_cart(uid: str) -> dict:
    conn = db.get_conn()
    cart = view_cart(uid)
    if cart["cart_id"]:
        conn.execute("DELETE FROM cart_items WHERE cart_id=?", (cart["cart_id"],))
        conn.commit()
    return view_cart(uid)


# --------------------------------------------------------------------------- #
# Preview / confirmation / place order
# --------------------------------------------------------------------------- #


def preview_order(uid: str) -> dict:
    """Build an order preview and return a confirmation id.

    The confirmation id is the only thing place_order will accept. It is a
    random opaque token stored with an expiry, bound to the current cart
    snapshot and total, so a stale or reused id cannot place a different order.
    """
    conn = db.get_conn()
    cart = view_cart(uid)
    if not cart["cart_id"] or not cart["items"]:
        raise CommerceError("Your cart is empty", "empty")

    # Final guardrail sweep over the whole cart (defense in depth).
    user = _user(uid)
    user_allergens = _load_allergens(user["allergens"])
    for it in cart["items"]:
        bad = violates_allergen(user_allergens, it)
        if bad:
            raise CommerceError(
                f"{it['name']} contains allergen(s) {', '.join(bad)}; remove it before ordering",
                "allergen",
            )
        if not diet_allows(user["diet"], it):
            raise CommerceError(f"{it['name']} breaks your {user['diet']} diet", "diet")

    # Closed-restaurant check at preview time too.
    rest = conn.execute(
        "SELECT * FROM restaurants WHERE id=?", (cart["restaurant_id"],)
    ).fetchone()
    if not rest or not rest["is_open"]:
        raise CommerceError("The restaurant is closed and cannot take orders", "closed")

    rest_dict = dict(rest)
    eta = eta_for_dish(
        {"prep_minutes": max(it["prep_minutes"] for it in cart["items"])},
        rest_dict,
        user["city"],
    )
    confirmation_id = "CF" + secrets.token_urlsafe(18)
    now = _now()
    snapshot = json.dumps(
        {
            "cart_id": cart["cart_id"],
            "restaurant_id": cart["restaurant_id"],
            "items": [
                {
                    "dish_id": it["dish_id"],
                    "name": it["name"],
                    "price": it["price"],
                    "quantity": it["quantity"],
                }
                for it in cart["items"]
            ],
            "total": cart["total"],
            "item_count": cart["item_count"],
            "eta_minutes": eta,
            "address": user["address"],
        }
    )
    conn.execute(
        "INSERT INTO confirmations (confirmation_id,order_id,user_id,cart_id,total,snapshot,expires_at,used,created_at)"
        " VALUES (?,?,?,?,?,?,?,?,?)",
        (
            confirmation_id,
            None,
            uid,
            cart["cart_id"],
            cart["total"],
            snapshot,
            _iso(now + timedelta(minutes=CONFIRMATION_TTL_MINUTES)),
            0,
            _iso(now),
        ),
    )
    conn.commit()
    return {
        "confirmation_id": confirmation_id,
        "restaurant_id": cart["restaurant_id"],
        "restaurant_name": rest_dict["name"],
        "items": cart["items"],
        "total": cart["total"],
        "item_count": cart["item_count"],
        "eta_minutes": eta,
        "address": user["address"],
        "expires_in_minutes": CONFIRMATION_TTL_MINUTES,
        "requires_confirmation": cart["total"] >= LARGE_ORDER_THRESHOLD,
    }


def place_order(uid: str, confirmation_id: str, force: bool = False) -> dict:
    """Place an order. Requires a valid, unexpired confirmation id.

    The whole validate → consume-confirmation → insert-order flow runs in a
    single BEGIN IMMEDIATE transaction so two concurrent calls with the same
    confirmation id cannot both place an order.
    """
    conn = db.get_conn()
    conn.execute("PRAGMA busy_timeout = 5000")
    try:
        conn.execute("BEGIN IMMEDIATE")
        user = _user(uid)
        if not confirmation_id:
            raise CommerceError(
                "A confirmation id from preview_order is required to place an order",
                "confirmation_required",
            )
        row = conn.execute(
            "SELECT * FROM confirmations WHERE confirmation_id=?", (confirmation_id,)
        ).fetchone()
        if not row:
            raise CommerceError("Invalid confirmation id", "invalid_confirmation")
        conf = dict(row)
        if conf["user_id"] != uid:
            raise CommerceError(
                "This confirmation id belongs to another user", "forbidden"
            )
        if conf["used"]:
            raise CommerceError(
                "This confirmation has already been used.", "confirmation_used"
            )
        if _parse(conf["expires_at"]) < _now():
            raise CommerceError(
                "This confirmation id has expired", "expired_confirmation"
            )

        # Budget guardrail: ₹2,000 or more requires explicit force confirmation.
        total = int(conf["total"])
        if total >= LARGE_ORDER_THRESHOLD and not force:
            raise CommerceError(
                f"Order total is ₹{total}, which is ₹{LARGE_ORDER_THRESHOLD} or more. "
                "Please confirm this larger order explicitly.",
                "needs_confirmation",
            )

        snapshot = json.loads(conf["snapshot"])
        cart_id = conf["cart_id"]
        # Re-verify the live cart still matches the snapshot (no tampering).
        # Compare exact (dish_id, quantity, price) tuples so same-total /
        # same-count item swaps since preview are also rejected.
        live = view_cart(uid)
        live_tuples = sorted(
            (it["dish_id"], it["quantity"], it["price"]) for it in live["items"]
        )
        snapshot_tuples = sorted(
            (it["dish_id"], it["quantity"], it["price"])
            for it in snapshot.get("items", [])
        )
        if live["cart_id"] != cart_id or live_tuples != snapshot_tuples:
            raise CommerceError(
                "The cart has changed since preview; please preview again",
                "stale_confirmation",
            )

        # Final guardrail sweep.
        user_allergens = _load_allergens(user["allergens"])
        for it in live["items"]:
            bad = violates_allergen(user_allergens, it)
            if bad:
                raise CommerceError(
                    f"{it['name']} contains allergen(s) {', '.join(bad)}", "allergen"
                )
            if not diet_allows(user["diet"], it):
                raise CommerceError(
                    f"{it['name']} breaks your {user['diet']} diet", "diet"
                )

        rest = get_restaurant(live["restaurant_id"])
        if not rest["is_open"]:
            raise CommerceError(
                "The restaurant is closed and cannot take orders", "closed"
            )

        order_id = _new_id("O")
        now = _now()
        eta = snapshot.get("eta_minutes")
        conn.execute(
            "INSERT INTO orders (id,user_id,cart_id,restaurant_id,status,total,item_count,"
            "delivery_address,eta_minutes,placed_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                order_id,
                uid,
                cart_id,
                live["restaurant_id"],
                "PLACED",
                total,
                live["item_count"],
                user["address"],
                eta,
                _iso(now),
                _iso(now),
            ),
        )
        # Atomically consume the confirmation (after the order row exists, so
        # the order_id FK is satisfied): exactly one concurrent caller can
        # flip used=0 → used=1 (rowcount check); the rest roll back.
        cur = conn.execute(
            "UPDATE confirmations SET used=1, order_id=? "
            "WHERE confirmation_id=? AND user_id=? AND used=0",
            (order_id, confirmation_id, uid),
        )
        if cur.rowcount != 1:
            raise CommerceError(
                "This confirmation has already been used.", "confirmation_used"
            )
        conn.execute("UPDATE carts SET status='converted' WHERE id=?", (cart_id,))
        conn.commit()
    except sqlite3.OperationalError as e:
        conn.rollback()
        raise CommerceError("Database is busy, please retry", "database_locked") from e
    except Exception:
        conn.rollback()
        raise
    return get_order(order_id)


def get_order(order_id: str) -> dict:
    conn = db.get_conn()
    row = conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
    if not row:
        raise CommerceError(f"Order {order_id} not found", "not_found")
    o = dict(row)
    return o


def get_latest_pending_confirmation(uid: str) -> dict | None:
    """Return the newest still-usable preview confirmation for `uid`, or None.

    A confirmation is usable when it is unused, unexpired, and the live cart
    still matches its snapshot (same dishes/quantities/prices). The returned
    dict mirrors the `preview_order` result shape (plus `snapshot` and
    `cart_id`) so callers can treat it as `last_preview` state.
    """
    conn = db.get_conn()
    live = view_cart(uid)
    if not live["cart_id"] or not live["items"]:
        return None
    live_tuples = sorted(
        (it["dish_id"], it["quantity"], it["price"]) for it in live["items"]
    )
    rows = conn.execute(
        "SELECT * FROM confirmations WHERE user_id=? AND used=0 ORDER BY created_at DESC",
        (uid,),
    ).fetchall()
    for row in rows:
        conf = dict(row)
        if _parse(conf["expires_at"]) <= _now():
            continue
        if conf["cart_id"] != live["cart_id"]:
            continue
        try:
            snapshot = json.loads(conf["snapshot"])
            snapshot_tuples = sorted(
                (it["dish_id"], it["quantity"], it["price"])
                for it in snapshot.get("items", [])
            )
        except (json.JSONDecodeError, TypeError, KeyError, AttributeError):
            continue
        if snapshot_tuples != live_tuples:
            continue
        total = int(conf["total"])
        return {
            "confirmation_id": conf["confirmation_id"],
            "cart_id": conf["cart_id"],
            "restaurant_id": snapshot.get("restaurant_id"),
            "items": snapshot.get("items", []),
            "item_count": snapshot.get("item_count", live["item_count"]),
            "total": total,
            "eta_minutes": snapshot.get("eta_minutes"),
            "address": snapshot.get("address"),
            "snapshot": snapshot,
            "expires_at": conf["expires_at"],
            "requires_confirmation": total >= LARGE_ORDER_THRESHOLD,
        }
    return None


def get_latest_order(uid: str) -> dict | None:
    """Return the newest order placed by `uid`, or None if they have none."""
    conn = db.get_conn()
    row = conn.execute(
        "SELECT * FROM orders WHERE user_id=? ORDER BY placed_at DESC LIMIT 1", (uid,)
    ).fetchone()
    return dict(row) if row else None


def track_order(uid: str, order_id: str) -> dict:
    conn = db.get_conn()
    row = conn.execute(
        "SELECT * FROM orders WHERE id=? AND user_id=?", (order_id, uid)
    ).fetchone()
    if not row:
        raise CommerceError("Order not found", "not_found")
    o = dict(row)
    # Advance the simulator on read so tracking reflects the current state.
    if _advance_order(conn, o):
        conn.commit()
    o = dict(conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone())
    rest = conn.execute(
        "SELECT name FROM restaurants WHERE id=?", (o["restaurant_id"],)
    ).fetchone()
    o["restaurant_name"] = rest["name"] if rest else ""
    o["elapsed_minutes"] = int((_now() - _parse(o["placed_at"])).total_seconds() // 60)
    return o


def cancel_order(uid: str, order_id: str) -> dict:
    conn = db.get_conn()
    conn.execute("PRAGMA busy_timeout = 5000")
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM orders WHERE id=? AND user_id=?", (order_id, uid)
        ).fetchone()
        if not row:
            raise CommerceError("Order not found", "not_found")
        o = dict(row)
        if o["status"] == "DELIVERED":
            raise CommerceError("Cannot cancel a delivered order", "not_cancelable")
        if o["status"] == "CANCELLED":
            already = get_order(order_id)
            already["already_cancelled"] = True
            conn.commit()
            return already
        # Cancel only while still in early lifecycle stages. The conditional
        # UPDATE re-checks status in the same write transaction, so a
        # concurrent simulator advance cannot be silently overwritten.
        if o["status"] not in ("PLACED", "ACCEPTED"):
            raise CommerceError(
                f"Cannot cancel an order already {o['status']}", "not_cancelable"
            )
        cur = conn.execute(
            "UPDATE orders SET status='CANCELLED', updated_at=? "
            "WHERE id=? AND user_id=? AND status IN ('PLACED', 'ACCEPTED')",
            (_iso(_now()), order_id, uid),
        )
        if cur.rowcount != 1:
            raise CommerceError(
                f"Cannot cancel an order already {o['status']}", "not_cancelable"
            )
        conn.commit()
    except sqlite3.OperationalError as e:
        conn.rollback()
        raise CommerceError("Database is busy, please retry", "database_locked") from e
    except Exception:
        conn.rollback()
        raise
    return get_order(order_id)


def _user(uid: str) -> dict:
    conn = db.get_conn()
    row = conn.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    if not row:
        raise CommerceError("User not found", "not_found")
    return dict(row)


def _parse(iso: str) -> datetime:
    return datetime.fromisoformat(iso)


# --------------------------------------------------------------------------- #
# Order-status simulator
# --------------------------------------------------------------------------- #

# Time (minutes, simulated from placed_at) at which an order transitions.
LIFECYCLE = [
    ("PLACED", 0),
    ("ACCEPTED", 1),
    ("PREPARING", 3),
    ("OUT_FOR_DELIVERY", 8),
    ("DELIVERED", None),  # transitions at eta_minutes
]


def _advance_order(conn, order: dict) -> bool:
    """Advance a single order's status based on elapsed real time.

    We use real elapsed time scaled so the lifecycle is observable: the
    thresholds above are in "sim minutes" and each real minute counts as
    ~2 sim minutes (so ACCEPTED appears quickly, DELIVERED at ~eta/2 real
    minutes). This keeps the simulator deterministic and testable.
    """
    if order["status"] in ("DELIVERED", "CANCELLED"):
        return False
    elapsed = (_now() - _parse(order["placed_at"])).total_seconds() / 60.0
    sim_minutes = elapsed * 2.0
    eta = order.get("eta_minutes") or 30
    target = None
    for status, at in LIFECYCLE:
        if status == "DELIVERED":
            if sim_minutes >= eta:
                target = "DELIVERED"
            break
        if sim_minutes >= at and order["status"] != status:
            target = status
    if target and order["status"] != target:
        conn.execute(
            "UPDATE orders SET status=?, updated_at=? WHERE id=?",
            (target, _iso(_now()), order["id"]),
        )
        return True
    return False


def advance_all_orders() -> int:
    """Advance every active order. Called by the background simulator and on read."""
    conn = db.get_conn()
    rows = conn.execute(
        "SELECT * FROM orders WHERE status IN ('PLACED','ACCEPTED','PREPARING','OUT_FOR_DELIVERY')"
    ).fetchall()
    n = 0
    for r in rows:
        if _advance_order(conn, dict(r)):
            n += 1
    if n:
        conn.commit()
    return n
