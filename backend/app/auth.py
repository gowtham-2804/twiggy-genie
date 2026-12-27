"""
Authentication and user profile management.

Users have: email, name, password hash, address, diet (veg / egggetarian /
nonveg / jain), allergens (list) and a default budget.

Tokens are opaque random strings; only their SHA-256 hashes are stored in
the `tokens` table (with an expiry). The raw token is returned only on issuance.
They are used as the MCP bearer token and for the REST API.

The eval token endpoint (`/api/eval/token`) creates a fresh user with a
requested profile and returns a usable token — see `create_eval_user`.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any

from . import db

VALID_DIETS = {"veg", "eggetarian", "nonveg", "jain"}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def hash_password(password: str, salt: str | None = None) -> str:
    salt = salt or secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 120_000)
    return f"{salt}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        salt, _ = stored.split("$", 1)
    except ValueError:
        return False
    return hmac.compare_digest(hash_password(password, salt), stored)


def _new_id(prefix: str) -> str:
    return f"{prefix}{secrets.token_hex(8)}"


def _public_user(row) -> dict[str, Any]:
    """Strip the password hash from a user row before returning it."""
    u = dict(row)
    u.pop("password_hash", None)
    # Allergens are stored as a JSON string; expose them as a list.
    raw_allergens = u.get("allergens")
    if isinstance(raw_allergens, str):
        try:
            parsed = json.loads(raw_allergens)
        except (json.JSONDecodeError, TypeError):
            parsed = []
        u["allergens"] = parsed if isinstance(parsed, list) else []
    elif not isinstance(raw_allergens, list):
        u["allergens"] = []
    return u


def register_user(
    email: str,
    name: str,
    password: str,
    diet: str,
    allergens: list[str],
    city: str,
    address: str = "",
    default_budget: int = 2000,
) -> dict[str, Any]:
    email = (email or "").strip().lower()
    diet = (diet or "veg").strip().lower()
    if diet not in VALID_DIETS:
        raise ValueError(
            f"Invalid diet '{diet}'. Must be one of {sorted(VALID_DIETS)}."
        )
    city = (city or "").strip()
    if not email or not name or not password:
        raise ValueError("email, name and password are required")
    conn = db.get_conn()
    if conn.execute("SELECT 1 FROM users WHERE email=?", (email,)).fetchone():
        raise ValueError("A user with that email already exists")
    uid = _new_id("U")
    now = _iso(_now())
    conn.execute(
        "INSERT INTO users (id,email,name,password_hash,diet,allergens,city,address,default_budget,created_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?)",
        (
            uid,
            email,
            name,
            hash_password(password),
            diet,
            json.dumps(allergens or []),
            city,
            address,
            int(default_budget),
            now,
        ),
    )
    conn.commit()
    return get_user_by_id(uid)


def authenticate(email: str, password: str) -> dict[str, Any]:
    email = (email or "").strip().lower()
    conn = db.get_conn()
    row = conn.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
    if not row or not verify_password(password, row["password_hash"]):
        raise ValueError("Invalid email or password")
    return _public_user(row)


def get_user_by_id(uid: str) -> dict[str, Any]:
    conn = db.get_conn()
    row = conn.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    if not row:
        raise ValueError("User not found")
    return _public_user(row)


def _hash_token(token: str) -> str:
    """Hash a bearer token for storage/lookup; the raw token is never stored."""
    return hashlib.sha256(token.encode()).hexdigest()


def get_user_by_token(token: str) -> dict[str, Any] | None:
    """Resolve a bearer token to its user, returning None if invalid/expired."""
    if not token:
        return None
    conn = db.get_conn()
    token_hash = _hash_token(token)
    trow = conn.execute("SELECT * FROM tokens WHERE token=?", (token_hash,)).fetchone()
    if not trow:
        return None
    if _parse(trow["expires_at"]) < _now():
        conn.execute("DELETE FROM tokens WHERE token=?", (token_hash,))
        conn.commit()
        return None
    urow = conn.execute("SELECT * FROM users WHERE id=?", (trow["user_id"],)).fetchone()
    if not urow:
        return None
    return _public_user(urow)


def issue_token(uid: str, ttl_hours: int = 24 * 7) -> str:
    token = secrets.token_urlsafe(32)
    now = _now()
    conn = db.get_conn()
    # Opportunistically drop expired tokens so the table does not grow
    # unboundedly (lookup also deletes the specific expired token used).
    conn.execute("DELETE FROM tokens WHERE expires_at < ?", (_iso(now),))
    conn.execute(
        "INSERT INTO tokens (token,user_id,expires_at,created_at) VALUES (?,?,?,?)",
        (_hash_token(token), uid, _iso(now + timedelta(hours=ttl_hours)), _iso(now)),
    )
    conn.commit()
    return token


def _parse(iso: str) -> datetime:
    return datetime.fromisoformat(iso)


def create_eval_user(
    diet: str, allergens: list[str], city: str, budget: int
) -> dict[str, Any]:
    """Create a fresh user with an eval profile and return {token, user}.

    Used by `POST /api/eval/token`. Emails are unique per call so repeated
    eval runs always get a clean user.
    """
    diet = (diet or "veg").strip().lower()
    if diet not in VALID_DIETS:
        raise ValueError(
            f"Invalid diet '{diet}'. Must be one of {sorted(VALID_DIETS)}."
        )
    email = f"eval_{secrets.token_hex(6)}@twiggy.test"
    name = f"Eval User {secrets.token_hex(3)}"
    user = register_user(
        email=email,
        name=name,
        password=secrets.token_urlsafe(12),
        diet=diet,
        allergens=allergens or [],
        city=city,
        address=f"Delivery point, {city}",
        default_budget=int(budget),
    )
    token = issue_token(user["id"])
    return {"token": token, "user": user}
