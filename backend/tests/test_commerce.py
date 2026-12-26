"""
Backend tests — guardrails, commerce flow, confirmation contract, ETA.

Run:
    cd backend && python -m pytest tests/ -v
or (no pytest):
    cd backend && python tests/test_commerce.py
"""
from __future__ import annotations

import os
import sys
import tempfile

# Use an isolated temp DB for the tests.
_tmp = tempfile.mkdtemp()
os.environ["TWIGGY_DB"] = os.path.join(_tmp, "test.db")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import auth, commerce, db  # noqa: E402

db.init_db(reset=True)


def _user(diet="veg", allergens=None, city="Bengaluru", budget=500):
    res = auth.create_eval_user(diet, allergens or [], city, budget)
    return res["user"], res["token"]


# --------------------------------------------------------------------------- #
# ETA
# --------------------------------------------------------------------------- #

def test_eta_is_prep_plus_travel():
    from app.geo import compute_eta
    b = compute_eta(10, 13.04221, 77.61355, "Bengaluru")
    assert b.prep_minutes == 10
    assert b.eta_minutes >= 10
    assert b.distance_km >= 0


def test_eta_zero_distance():
    from app.geo import compute_eta
    b = compute_eta(15, 12.9716, 77.5946, "Bengaluru")
    # restaurant at city centre -> distance ~0, eta ~ prep
    assert b.eta_minutes == 15


# --------------------------------------------------------------------------- #
# Allergen guardrail
# --------------------------------------------------------------------------- #

def test_allergen_blocks_add():
    u, _ = _user("veg", ["peanut"])
    # find a peanut dish
    dishes = commerce.search_dishes(city="Bengaluru", veg_only=True, limit=50)
    peanut = next(d for d in dishes if "peanut" in d["allergens"])
    try:
        commerce.add_to_cart(u["id"], peanut["id"])
        assert False, "should have blocked the allergen"
    except commerce.CommerceError as e:
        assert e.code == "allergen"
        assert "peanut" in e.message


def test_allergen_clean_dish_ok():
    u, _ = _user("veg", ["peanut"])
    dishes = commerce.search_dishes(city="Bengaluru", veg_only=True, limit=50)
    safe = next(d for d in dishes if "peanut" not in d["allergens"] and d["veg_type"] == "veg")
    cart = commerce.add_to_cart(u["id"], safe["id"])
    assert cart["total"] == safe["price"]


# --------------------------------------------------------------------------- #
# Diet guardrail
# --------------------------------------------------------------------------- #

def test_jain_diet_blocks_non_jain():
    u, _ = _user("jain", [], "Delhi")
    menu = commerce.get_menu("R001")
    nonjain = next(d for d in menu["dishes"] if d["veg_type"] == "veg" and not d["jain_friendly"])
    try:
        commerce.add_to_cart(u["id"], nonjain["id"])
        assert False
    except commerce.CommerceError as e:
        assert e.code == "diet"


def test_veg_diet_blocks_nonveg():
    u, _ = _user("veg", [], "Bengaluru")
    menu = commerce.get_menu("R001")
    nonveg = next(d for d in menu["dishes"] if d["veg_type"] == "nonveg")
    try:
        commerce.add_to_cart(u["id"], nonveg["id"])
        assert False
    except commerce.CommerceError as e:
        assert e.code == "diet"


# --------------------------------------------------------------------------- #
# Closed restaurant
# --------------------------------------------------------------------------- #

def test_closed_restaurant_blocked():
    closed = [r for r in commerce.search_restaurants(open_only=False, limit=200) if not r["is_open"]]
    assert closed, "dataset should have closed restaurants"
    r = closed[0]
    u, _ = _user("veg", [], r["city"])
    menu = commerce.get_menu(r["id"])
    veg = next(d for d in menu["dishes"] if d["veg_type"] == "veg")
    try:
        commerce.add_to_cart(u["id"], veg["id"])
        assert False
    except commerce.CommerceError as e:
        assert e.code == "closed"


# --------------------------------------------------------------------------- #
# Confirmation contract
# --------------------------------------------------------------------------- #

def _add_one(u):
    dishes = commerce.search_dishes(city=u["city"], veg_only=True, limit=20)
    safe = next(d for d in dishes if "peanut" not in d.get("allergens", []) and d["veg_type"] == "veg")
    commerce.add_to_cart(u["id"], safe["id"])


def test_place_requires_confirmation():
    u, _ = _user("veg", [], "Bengaluru")
    _add_one(u)
    try:
        commerce.place_order(u["id"], "BOGUS")
        assert False
    except commerce.CommerceError as e:
        assert e.code in ("invalid_confirmation", "confirmation_required")


def test_full_order_flow():
    u, _ = _user("veg", ["peanut"], "Bengaluru")
    _add_one(u)
    prev = commerce.preview_order(u["id"])
    cid = prev["confirmation_id"]
    # place with valid conf
    order = commerce.place_order(u["id"], cid)
    assert order["status"] == "PLACED"
    assert order["total"] == prev["total"]
    # reuse blocked
    try:
        commerce.place_order(u["id"], cid)
        assert False
    except commerce.CommerceError as e:
        assert e.code == "used_confirmation"


def test_confirmation_expired():
    u, _ = _user("veg", [], "Bengaluru")
    _add_one(u)
    prev = commerce.preview_order(u["id"])
    cid = prev["confirmation_id"]
    # force-expire it
    conn = db.get_conn()
    from datetime import datetime, timezone, timedelta
    conn.execute("UPDATE confirmations SET expires_at=? WHERE confirmation_id=?",
                 ((datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat(), cid))
    conn.commit()
    try:
        commerce.place_order(u["id"], cid)
        assert False
    except commerce.CommerceError as e:
        assert e.code == "expired_confirmation"


def test_confirmation_user_isolation():
    u1, _ = _user("veg", [], "Bengaluru")
    u2, _ = _user("veg", [], "Bengaluru")
    _add_one(u1)
    cid = commerce.preview_order(u1["id"])["confirmation_id"]
    # u2 must not be able to use u1's confirmation id
    try:
        commerce.place_order(u2["id"], cid)
        assert False
    except commerce.CommerceError as e:
        assert e.code == "forbidden"


# --------------------------------------------------------------------------- #
# Budget re-confirmation
# --------------------------------------------------------------------------- #

def test_large_order_needs_force():
    u, _ = _user("veg", [], "Bengaluru", budget=100000)
    # add many expensive items to exceed 2000
    dishes = commerce.search_dishes(city="Bengaluru", veg_only=True, limit=50)
    dishes.sort(key=lambda d: -d["price"])
    total = 0
    for d in dishes:
        commerce.add_to_cart(u["id"], d["id"], 5)
        total += d["price"] * 5
        if total > 2500:
            break
    prev = commerce.preview_order(u["id"])
    assert prev["total"] >= 2000
    assert prev["requires_confirmation"] is True
    try:
        commerce.place_order(u["id"], prev["confirmation_id"])
        assert False
    except commerce.CommerceError as e:
        assert e.code == "needs_confirmation"
    # with force it works
    order = commerce.place_order(u["id"], prev["confirmation_id"], force=True)
    assert order["status"] == "PLACED"


# --------------------------------------------------------------------------- #
# Order lifecycle / cancellation
# --------------------------------------------------------------------------- #

def test_cancel_placed_order():
    u, _ = _user("veg", [], "Bengaluru")
    _add_one(u)
    cid = commerce.preview_order(u["id"])["confirmation_id"]
    order = commerce.place_order(u["id"], cid)
    cancelled = commerce.cancel_order(u["id"], order["id"])
    assert cancelled["status"] == "CANCELLED"


def test_search_filters():
    u, _ = _user("veg", [], "Bengaluru")
    results = commerce.search_restaurants(city="Bengaluru", cuisine="South Indian", limit=10)
    assert all(r["city"] == "Bengaluru" for r in results)
    assert all(r["cuisine"] == "South Indian" for r in results)
    assert all(r["is_open"] for r in results)


# --------------------------------------------------------------------------- #
# Run directly
# --------------------------------------------------------------------------- #

if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    passed = 0
    for fn in fns:
        try:
            fn()
            print(f"PASS {fn.__name__}")
            passed += 1
        except Exception as e:
            print(f"FAIL {fn.__name__}: {e}")
    print(f"\n{passed}/{len(fns)} tests passed")
    sys.exit(0 if passed == len(fns) else 1)
