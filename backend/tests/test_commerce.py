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
    safe = next(
        d for d in dishes if "peanut" not in d["allergens"] and d["veg_type"] == "veg"
    )
    cart = commerce.add_to_cart(u["id"], safe["id"])
    assert cart["total"] == safe["price"]


# --------------------------------------------------------------------------- #
# Diet guardrail
# --------------------------------------------------------------------------- #


def test_jain_diet_blocks_non_jain():
    u, _ = _user("jain", [], "Delhi")
    menu = commerce.get_menu("R001")
    nonjain = next(
        d for d in menu["dishes"] if d["veg_type"] == "veg" and not d["jain_friendly"]
    )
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
    closed = [
        r
        for r in commerce.search_restaurants(open_only=False, limit=200)
        if not r["is_open"]
    ]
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
    safe = next(
        d
        for d in dishes
        if "peanut" not in d.get("allergens", []) and d["veg_type"] == "veg"
    )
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
        assert e.code == "confirmation_used"


def test_confirmation_expired():
    u, _ = _user("veg", [], "Bengaluru")
    _add_one(u)
    prev = commerce.preview_order(u["id"])
    cid = prev["confirmation_id"]
    # force-expire it
    conn = db.get_conn()
    from datetime import datetime, timezone, timedelta

    conn.execute(
        "UPDATE confirmations SET expires_at=? WHERE confirmation_id=?",
        ((datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat(), cid),
    )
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
    # Build a >2000 total from quantity of one dish: a cart may only hold
    # items from a single restaurant, so don't accumulate across dishes.
    dishes = commerce.search_dishes(city="Bengaluru", veg_only=True, limit=50)
    dishes.sort(key=lambda d: -d["price"])
    commerce.add_to_cart(u["id"], dishes[0]["id"], 10)
    total = dishes[0]["price"] * 10
    assert total > 2500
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
    results = commerce.search_restaurants(
        city="Bengaluru", cuisine="South Indian", limit=10
    )
    assert all(r["city"] == "Bengaluru" for r in results)
    assert all(r["cuisine"] == "South Indian" for r in results)
    assert all(r["is_open"] for r in results)


# --------------------------------------------------------------------------- #
# Audit fixes: allergens type, pending-confirmation hydration, mixed cart,
# set_item_quantity guardrails, snapshot tuple check
# --------------------------------------------------------------------------- #


def test_public_user_allergens_is_list():
    import secrets as _secrets

    user = auth.register_user(
        email=f"public_{_secrets.token_hex(4)}@twiggy.test",
        name="Public User",
        password="password",
        diet="veg",
        allergens=["peanut", "egg"],
        city="Bengaluru",
    )
    assert isinstance(user["allergens"], list)
    assert user["allergens"] == ["peanut", "egg"]
    by_token = auth.get_user_by_token(auth.issue_token(user["id"]))
    assert by_token["allergens"] == ["peanut", "egg"]
    # Safe fallbacks in _public_user itself.
    assert (
        auth._public_user({"password_hash": "x", "allergens": "not json"})["allergens"]
        == []
    )
    assert (
        auth._public_user({"password_hash": "x", "allergens": None})["allergens"] == []
    )
    assert auth._public_user({"password_hash": "x"})["allergens"] == []
    assert "password_hash" not in auth._public_user(
        {"password_hash": "x", "allergens": "[]"}
    )


def test_get_latest_pending_confirmation_lifecycle():
    u, _ = _user("veg", ["peanut"], "Bengaluru")
    _add_one(u)
    prev = commerce.preview_order(u["id"])
    latest = commerce.get_latest_pending_confirmation(u["id"])
    assert latest is not None
    assert latest["confirmation_id"] == prev["confirmation_id"]
    assert latest["cart_id"] == commerce.view_cart(u["id"])["cart_id"]
    assert latest["total"] == prev["total"]
    assert latest["requires_confirmation"] is False
    assert latest["snapshot"]["items"][0]["dish_id"] == prev["items"][0]["dish_id"]
    assert commerce.get_latest_order(u["id"]) is None
    # After use: no pending confirmation, but the order is hydratable.
    order = commerce.place_order(u["id"], prev["confirmation_id"])
    assert commerce.get_latest_pending_confirmation(u["id"]) is None
    assert commerce.get_latest_order(u["id"])["id"] == order["id"]
    # Cart change after preview: no longer matches -> None.
    u2, _ = _user("veg", ["peanut"], "Bengaluru")
    _add_one(u2)
    prev2 = commerce.preview_order(u2["id"])
    assert commerce.get_latest_pending_confirmation(u2["id"]) is not None
    commerce.remove_from_cart(u2["id"], prev2["items"][0]["dish_id"])
    assert commerce.get_latest_pending_confirmation(u2["id"]) is None


def test_add_to_cart_mixed_restaurant_blocked():
    u, _ = _user("veg", [], "Bengaluru")
    rests = commerce.search_restaurants(city="Bengaluru", limit=10)
    assert len(rests) >= 2
    first = next(
        d for d in commerce.get_menu(rests[0]["id"])["dishes"] if d["veg_type"] == "veg"
    )
    second = next(
        d for d in commerce.get_menu(rests[1]["id"])["dishes"] if d["veg_type"] == "veg"
    )
    commerce.add_to_cart(u["id"], first["id"])
    try:
        commerce.add_to_cart(u["id"], second["id"])
        assert False, "should have blocked mixing restaurants"
    except commerce.CommerceError as e:
        assert e.code == "mixed_restaurant"
    cart = commerce.view_cart(u["id"])
    assert cart["item_count"] == 1
    assert cart["items"][0]["dish_id"] == first["id"]


def test_set_item_quantity_guardrails_on_increase():
    conn = db.get_conn()
    # Allergen: add a peanut dish allergy-free, then the profile gains the allergy.
    u, _ = _user("veg", [], "Bengaluru")
    dishes = commerce.search_dishes(city="Bengaluru", veg_only=True, limit=50)
    peanut = next(d for d in dishes if "peanut" in d["allergens"])
    commerce.add_to_cart(u["id"], peanut["id"], 3)
    conn.execute("UPDATE users SET allergens=? WHERE id=?", ('["peanut"]', u["id"]))
    conn.commit()
    try:
        commerce.set_item_quantity(u["id"], peanut["id"], 4)
        assert False, "should have blocked the allergen increase"
    except commerce.CommerceError as e:
        assert e.code == "allergen"
    # Decrease and removal are still allowed.
    cart = commerce.set_item_quantity(u["id"], peanut["id"], 2)
    assert cart["items"][0]["quantity"] == 2
    cart = commerce.set_item_quantity(u["id"], peanut["id"], 0)
    assert cart["items"] == []

    # Diet: add a non-jain veg dish, then the profile becomes jain.
    u2, _ = _user("veg", [], "Bengaluru")
    nonjain = next(
        d
        for d in commerce.get_menu("R001")["dishes"]
        if d["veg_type"] == "veg" and not d["jain_friendly"]
    )
    commerce.add_to_cart(u2["id"], nonjain["id"], 1)
    conn.execute("UPDATE users SET diet='jain' WHERE id=?", (u2["id"],))
    conn.commit()
    try:
        commerce.set_item_quantity(u2["id"], nonjain["id"], 2)
        assert False, "should have blocked the diet increase"
    except commerce.CommerceError as e:
        assert e.code == "diet"

    # Closed restaurant: increase blocked, removal allowed; always restore.
    u3, _ = _user("veg", [], "Bengaluru")
    safe = next(
        d
        for d in commerce.search_dishes(city="Bengaluru", veg_only=True, limit=50)
        if "peanut" not in d["allergens"]
    )
    commerce.add_to_cart(u3["id"], safe["id"], 1)
    rest_id = safe["restaurant_id"]
    conn.execute("UPDATE restaurants SET is_open=0 WHERE id=?", (rest_id,))
    conn.commit()
    try:
        try:
            commerce.set_item_quantity(u3["id"], safe["id"], 2)
            assert False, "should have blocked the closed-restaurant increase"
        except commerce.CommerceError as e:
            assert e.code == "closed"
        cart = commerce.set_item_quantity(u3["id"], safe["id"], 0)
        assert cart["items"] == []
    finally:
        conn.execute("UPDATE restaurants SET is_open=1 WHERE id=?", (rest_id,))
        conn.commit()


def test_place_order_rejects_same_total_swap():
    u, _ = _user("veg", ["peanut"], "Bengaluru")
    _add_one(u)
    first = commerce.view_cart(u["id"])["items"][0]
    prev = commerce.preview_order(u["id"])
    candidates = [
        d
        for d in commerce.search_dishes(city="Bengaluru", veg_only=True, limit=500)
        if d["price"] == first["price"]
        and d["id"] != first["dish_id"]
        and "peanut" not in d["allergens"]
    ]
    assert candidates, "dataset should have a same-price safe alternative"
    commerce.remove_from_cart(u["id"], first["dish_id"])
    commerce.add_to_cart(u["id"], candidates[0]["id"], 1)
    live = commerce.view_cart(u["id"])
    # Same total and count as the preview — only the dish changed.
    assert live["total"] == prev["total"] and live["item_count"] == prev["item_count"]
    try:
        commerce.place_order(u["id"], prev["confirmation_id"])
        assert False, "should have rejected the swapped cart as stale"
    except commerce.CommerceError as e:
        assert e.code == "stale_confirmation"


# --------------------------------------------------------------------------- #
# P0 fixes: exact-2000 boundary, double-place, track/cancel statuses,
# hashed tokens, agent intent fallthroughs (fake MCP client)
# --------------------------------------------------------------------------- #


def test_place_order_exact_2000_boundary():
    u, _ = _user("veg", [], "Bengaluru")
    dishes = commerce.search_dishes(city="Bengaluru", veg_only=True, limit=500)
    target = next(d for d in dishes if 2000 % d["price"] == 0)
    commerce.add_to_cart(u["id"], target["id"], 2000 // target["price"])
    prev = commerce.preview_order(u["id"])
    assert prev["total"] == 2000
    assert prev["requires_confirmation"] is True
    # Exactly 2000 still requires force=true...
    try:
        commerce.place_order(u["id"], prev["confirmation_id"])
        assert False, "should require force at exactly 2000"
    except commerce.CommerceError as e:
        assert e.code == "needs_confirmation"
    # ...and the failed attempt rolled back, so force=true still works.
    order = commerce.place_order(u["id"], prev["confirmation_id"], force=True)
    assert order["status"] == "PLACED" and order["total"] == 2000


def test_place_order_double_place_single_order():
    u, _ = _user("veg", ["peanut"], "Bengaluru")
    _add_one(u)
    cid = commerce.preview_order(u["id"])["confirmation_id"]
    order = commerce.place_order(u["id"], cid)
    try:
        commerce.place_order(u["id"], cid)
        assert False, "second place with same confirmation should fail"
    except commerce.CommerceError as e:
        assert e.code == "confirmation_used"
    conn = db.get_conn()
    n = conn.execute(
        "SELECT COUNT(*) AS c FROM orders WHERE user_id=?", (u["id"],)
    ).fetchone()["c"]
    assert n == 1
    assert commerce.get_latest_order(u["id"])["id"] == order["id"]


def test_track_and_cancel_status_handling():
    u, _ = _user("veg", ["peanut"], "Bengaluru")
    _add_one(u)
    cid = commerce.preview_order(u["id"])["confirmation_id"]
    order = commerce.place_order(u["id"], cid)
    tracked = commerce.track_order(u["id"], order["id"])
    assert tracked["id"] == order["id"]
    cancelled = commerce.cancel_order(u["id"], order["id"])
    assert cancelled["status"] == "CANCELLED"
    # Re-cancelling is idempotent and flagged as already cancelled.
    again = commerce.cancel_order(u["id"], order["id"])
    assert again["status"] == "CANCELLED" and again.get("already_cancelled") is True
    assert commerce.track_order(u["id"], order["id"])["status"] == "CANCELLED"

    # A PREPARING order cannot be cancelled and is left untouched.
    u2, _ = _user("veg", ["peanut"], "Bengaluru")
    _add_one(u2)
    cid2 = commerce.preview_order(u2["id"])["confirmation_id"]
    order2 = commerce.place_order(u2["id"], cid2)
    conn = db.get_conn()
    conn.execute("UPDATE orders SET status='PREPARING' WHERE id=?", (order2["id"],))
    conn.commit()
    try:
        commerce.cancel_order(u2["id"], order2["id"])
        assert False, "PREPARING order should not be cancellable"
    except commerce.CommerceError as e:
        assert e.code == "not_cancelable"
    row = conn.execute(
        "SELECT status FROM orders WHERE id=?", (order2["id"],)
    ).fetchone()
    assert row["status"] == "PREPARING"

    # Track advances (and persists) to DELIVERED once eta has elapsed.
    from datetime import datetime, timedelta, timezone

    conn.execute(
        "UPDATE orders SET status='PLACED', placed_at=? WHERE id=?",
        ((datetime.now(timezone.utc) - timedelta(days=1)).isoformat(), order2["id"]),
    )
    conn.commit()
    delivered = commerce.track_order(u2["id"], order2["id"])
    assert delivered["status"] == "DELIVERED"
    row = conn.execute(
        "SELECT status FROM orders WHERE id=?", (order2["id"],)
    ).fetchone()
    assert row["status"] == "DELIVERED"
    try:
        commerce.cancel_order(u2["id"], order2["id"])
        assert False, "DELIVERED order should not be cancellable"
    except commerce.CommerceError as e:
        assert e.code == "not_cancelable"


def test_tokens_stored_hashed():
    import hashlib

    res = auth.create_eval_user("veg", ["peanut"], "Bengaluru", 500)
    raw_token = res["token"]
    conn = db.get_conn()
    rows = conn.execute(
        "SELECT token FROM tokens WHERE user_id=?", (res["user"]["id"],)
    ).fetchall()
    assert len(rows) == 1
    stored = rows[0]["token"]
    assert stored != raw_token
    assert stored == hashlib.sha256(raw_token.encode()).hexdigest()
    assert len(stored) == 64
    # Bearer lookup still works with the raw token; the hash itself is not a token.
    assert auth.get_user_by_token(raw_token)["id"] == res["user"]["id"]
    assert auth.get_user_by_token(stored) is None


class _FakeMCPClient:
    """Minimal recording fake: canned tool payloads, no network."""

    def __init__(self):
        self.calls = []
        self._initialized = False

    def initialize(self):
        self._initialized = True
        return {}

    def call_tool(self, name, args):
        self.calls.append((name, dict(args)))
        if name == "search_restaurants":
            return {
                "ok": True,
                "count": 1,
                "restaurants": [
                    {
                        "id": "R001",
                        "name": "Testaurant",
                        "city": "Bengaluru",
                        "rating": 4.5,
                    }
                ],
            }
        if name == "get_menu":
            return {
                "ok": True,
                "restaurant": {"id": "R001", "name": "Testaurant"},
                "dishes": [
                    {
                        "id": "D0001",
                        "name": "Masala Dosa",
                        "veg_type": "veg",
                        "jain_friendly": True,
                        "spice_level": 2,
                        "allergens": [],
                        "price": 200,
                        "prep_minutes": 10,
                        "rating": 4.5,
                        "eta_minutes": 20,
                        "restaurant_name": "Testaurant",
                    }
                ],
            }
        if name in ("add_to_cart", "view_cart"):
            cart = {
                "cart_id": "C1",
                "restaurant_id": "R001",
                "items": [
                    {
                        "dish_id": "D0001",
                        "name": "Masala Dosa",
                        "quantity": 1,
                        "price": 200,
                        "line_total": 200,
                    }
                ],
                "total": 200,
                "item_count": 1,
            }
            return {"ok": True, "cart": cart}
        if name == "preview_order":
            return {
                "ok": True,
                "confirmation_id": "CFtest",
                "total": 200,
                "eta_minutes": 20,
                "requires_confirmation": False,
                "items": [],
            }
        if name == "track_order":
            return {
                "ok": True,
                "order": {
                    "id": args.get("order_id"),
                    "status": "PLACED",
                    "eta_minutes": 20,
                },
            }
        if name == "cancel_order":
            return {
                "ok": True,
                "order": {
                    "id": args.get("order_id"),
                    "status": "CANCELLED",
                    "already_cancelled": True,
                },
            }
        return {"ok": True}


def _agent_module():
    # app.agent imports httpx at module level; the fake client never calls it,
    # so stub it when unavailable to keep this suite runnable without deps.
    try:
        from app import agent

        return agent
    except ModuleNotFoundError as e:
        if e.name != "httpx":
            raise
        import sys
        import types

        stub = types.ModuleType("httpx")

        def _no_post(*args, **kwargs):
            raise RuntimeError("httpx not available in test env (fake client used)")

        stub.post = _no_post
        sys.modules["httpx"] = stub
        from app import agent

        return agent


def _fake_agent(fake):
    user = {"id": "Utest", "city": "Bengaluru", "diet": "veg", "allergens": []}
    return _agent_module().GenieAgent(fake, user)


def _texts(events):
    return [ev.data.get("text", "") for ev in events if ev.type == "text"]


def test_agent_yes_without_preview_does_not_add_dish():
    fake = _FakeMCPClient()
    agent = _fake_agent(fake)
    texts = _texts(list(agent.run("yes")))
    assert any("nothing pending to confirm" in t for t in texts)
    assert fake.calls == []


def test_agent_track_cancel_zero_orders_do_not_add_dish():
    for message, verb in [("track my order", "track"), ("cancel my order", "cancel")]:
        fake = _FakeMCPClient()
        agent = _fake_agent(fake)
        assert agent.last_order_id is None
        texts = _texts(list(agent.run(message)))
        assert any(f"don't have any orders to {verb}" in t for t in texts), texts
        assert fake.calls == []


def test_agent_cancel_paneer_does_not_cancel_order():
    fake = _FakeMCPClient()
    agent = _fake_agent(fake)
    agent.last_order_id = "O1234567890abcdef"
    list(agent.run("cancel the paneer, add dosa"))
    called = [name for name, _ in fake.calls]
    assert "cancel_order" not in called
    assert "track_order" not in called
    # An explicit cancel of an already-cancelled order says so.
    fake2 = _FakeMCPClient()
    agent2 = _fake_agent(fake2)
    agent2.last_order_id = "O1234567890abcdef"
    texts = _texts(list(agent2.run("cancel my order")))
    assert any("was already cancelled" in t for t in texts)
    # An explicit order id in the message beats the hydrated latest order.
    fake3 = _FakeMCPClient()
    agent3 = _fake_agent(fake3)
    agent3.last_order_id = "Ooldoldoldoldold1"
    list(agent3.run("track order Oabcdef123456789"))
    assert fake3.calls == [("track_order", {"order_id": "Oabcdef123456789"})]


def test_parse_intent_word_boundaries_and_order_id():
    parse_request = _agent_module().parse_request
    assert parse_request("yes, actually make it dosa instead").confirm_token is False
    assert parse_request("Yes, place the order").confirm_token is True
    assert parse_request("yesterday I ordered biryani").confirm_token is False
    assert parse_request("cancel the paneer, add dosa").cancel_token is False
    assert parse_request("cancel my last order").cancel_token is True
    assert parse_request("where is a good dosa place?").track_token is False
    assert parse_request("where is my order?").track_token is True
    p = parse_request("track order Oabcdef123456789")
    assert p.order_id == "Oabcdef123456789" and p.track_token is True


# --------------------------------------------------------------------------- #
# P1 fixes: not_in_cart, agent cuisine/diet parsing, profile-diet filtering,
# targeted cart-item removal, MCP-tool argument alignment
# --------------------------------------------------------------------------- #


def test_set_item_quantity_not_in_cart_raises():
    u, _ = _user("veg", [], "Bengaluru")
    _add_one(u)
    in_cart_id = commerce.view_cart(u["id"])["items"][0]["dish_id"]
    other = next(
        d
        for d in commerce.search_dishes(city="Bengaluru", veg_only=True, limit=50)
        if d["id"] != in_cart_id
    )
    try:
        commerce.set_item_quantity(u["id"], other["id"], 2)
        assert False, "increasing a dish that is not in the cart should raise"
    except commerce.CommerceError as e:
        assert e.code == "not_in_cart"
    # Removing (qty 0) an absent dish stays a harmless no-op.
    cart = commerce.set_item_quantity(u["id"], other["id"], 0)
    assert [it["dish_id"] for it in cart["items"]] == [in_cart_id]


def test_parse_p1_diet_cuisine_and_quantities():
    parse_request = _agent_module().parse_request
    # "non-veg" contains "veg" but must not enable veg_only.
    assert parse_request("order a non-veg biryani").veg_only is False
    assert parse_request("get me non veg curry").veg_only is False
    assert parse_request("a vegetarian curry").veg_only is True
    # Dish words are not cuisines: no exact-match cuisine filter for them.
    p = parse_request("order a dosa")
    assert p.cuisine is None and p.dish_keyword == "dosa"
    p = parse_request("get paneer butter masala")
    assert p.cuisine is None and p.dish_keyword == "paneer"
    # Real cuisines still parse, deterministically, even beside a dish word.
    p = parse_request("south indian dosa please")
    assert p.cuisine == "South Indian" and p.dish_keyword == "dosa"
    p = parse_request("chinese noodles")
    assert p.cuisine == "Chinese" and p.dish_keyword == "noodles"
    # General "make it <N>" for digits and number words.
    assert parse_request("make it 3").edit_quantity == 3
    assert parse_request("make it three").edit_quantity == 3
    assert parse_request("make it 12").edit_quantity == 12
    assert parse_request("make it two").edit_quantity == 2
    # Named-item removal verbs feed remove_keyword.
    assert parse_request("remove the paneer").remove_keyword == "paneer"
    assert (
        parse_request("swap the paneer for something less spicy").remove_keyword
        == "paneer"
    )


def test_agent_filter_enforces_profile_diet():
    agent_mod = _agent_module()
    dishes = [
        {
            "id": "V",
            "name": "Veg Curry",
            "veg_type": "veg",
            "jain_friendly": False,
            "spice_level": 2,
            "allergens": [],
            "price": 100,
            "eta_minutes": 10,
        },
        {
            "id": "E",
            "name": "Egg Curry",
            "veg_type": "egg",
            "jain_friendly": False,
            "spice_level": 2,
            "allergens": [],
            "price": 100,
            "eta_minutes": 10,
        },
        {
            "id": "M",
            "name": "Chicken Curry",
            "veg_type": "nonveg",
            "jain_friendly": False,
            "spice_level": 2,
            "allergens": [],
            "price": 100,
            "eta_minutes": 10,
        },
    ]

    def filtered_ids(diet, text="curry"):
        fake = _FakeMCPClient()
        agent = _fake_agent(fake)
        agent.user = dict(agent.user, diet=diet)
        p = agent_mod.parse_request(text)  # no diet words -> veg_only stays False
        assert p.veg_only is False
        return [d["id"] for d in agent._filter_dishes(dishes, p)]

    # Profile diet applies even when the message never mentions diet.
    assert filtered_ids("veg") == ["V"]
    assert filtered_ids("eggetarian") == ["V", "E"]
    assert filtered_ids("nonveg") == ["V", "E", "M"]
    # Jain needs veg AND jain_friendly; unknown diets fail closed.
    assert filtered_ids("jain") == []
    assert filtered_ids("vegan") == []


def test_agent_search_args_match_mcp_tool_signature():
    fake = _FakeMCPClient()
    agent = _fake_agent(fake)
    list(agent.run("order a spicy dosa under 300"))
    search_args = [args for name, args in fake.calls if name == "search_restaurants"]
    assert search_args, "expected a search_restaurants call"
    for args in search_args:
        # search_restaurants declares only these; anything else is rejected
        # by strict MCP servers (jain/spice/price are filtered post-fetch).
        assert set(args) <= {
            "city",
            "cuisine",
            "veg_only",
            "min_rating",
            "max_eta",
            "limit",
        }, args
        assert "jain_only" not in args and "spice_level" not in args
        assert "max_price" not in args


def test_agent_swap_less_spicy_only_removes_named_item():
    class _SwapFake(_FakeMCPClient):
        def call_tool(self, name, args):
            if name == "view_cart":
                self.calls.append((name, dict(args)))
                cart = {
                    "cart_id": "C1",
                    "restaurant_id": "R001",
                    "items": [
                        {
                            "dish_id": "P001",
                            "name": "Paneer Butter Masala",
                            "quantity": 1,
                            "price": 300,
                            "line_total": 300,
                        },
                        {
                            "dish_id": "D0001",
                            "name": "Masala Dosa",
                            "quantity": 2,
                            "price": 200,
                            "line_total": 400,
                        },
                    ],
                    "total": 700,
                    "item_count": 3,
                }
                return {"ok": True, "cart": cart}
            if name == "get_menu":
                self.calls.append((name, dict(args)))
                return {
                    "ok": True,
                    "restaurant": {"id": "R001", "name": "Testaurant"},
                    "dishes": [
                        {
                            "id": "D0001",
                            "name": "Masala Dosa",
                            "veg_type": "veg",
                            "jain_friendly": True,
                            "spice_level": 5,
                            "allergens": [],
                            "price": 200,
                            "rating": 4.5,
                        },
                        {
                            "id": "I0001",
                            "name": "Mild Idli",
                            "veg_type": "veg",
                            "jain_friendly": True,
                            "spice_level": 1,
                            "allergens": [],
                            "price": 120,
                            "rating": 4.9,
                        },
                    ],
                }
            return super().call_tool(name, args)

    fake = _SwapFake()
    agent = _fake_agent(fake)
    list(agent.run("swap the dosa for something less spicy"))
    adds = [(a["dish_id"], a["quantity"]) for n, a in fake.calls if n == "add_to_cart"]
    removals = [(d, q) for d, q in adds if q < 0]
    additions = [(d, q) for d, q in adds if q > 0]
    # Only the named dosa is removed (its full quantity); paneer is untouched
    # and the milder replacement inherits the removed quantity.
    assert removals == [("D0001", -2)], adds
    assert additions == [("I0001", 2)], adds


def test_agent_remove_named_item_only():
    fake = _FakeMCPClient()
    agent = _fake_agent(fake)
    texts = _texts(list(agent.run("remove the dosa")))
    adds = [(a["dish_id"], a["quantity"]) for n, a in fake.calls if n == "add_to_cart"]
    assert adds == [("D0001", -1)], fake.calls
    assert any("Removed Masala Dosa" in t for t in texts)


def test_agent_refusal_alternative_button_flow():
    parse_request = _agent_module().parse_request
    # The refusal buttons are their own intents, not preview confirmations.
    p = parse_request("Yes, find a safe alternative")
    assert p.find_alternative is True and p.confirm_token is False
    p = parse_request("No, I'll choose something else")
    assert p.declined_alternative is True and p.confirm_token is False

    # Turn 1: allergen refusal offers the alternative; nothing is added.
    fake = _FakeMCPClient()
    agent = _fake_agent(fake)
    agent.user = dict(agent.user, allergens=["shellfish"])
    events = list(agent.run("order prawn curry"))
    asks = [ev.data for ev in events if ev.type == "ask"]
    assert asks and "Yes, find a safe alternative" in asks[0].get("options", [])
    assert "add_to_cart" not in [n for n, _ in fake.calls]

    # Turn 2: clicking the button searches for a (profile-safe) alternative
    # instead of hitting the nothing-pending guard.
    fake.calls.clear()
    texts = _texts(list(agent.run("Yes, find a safe alternative")))
    assert not any("nothing pending" in t for t in texts), texts
    called = [n for n, _ in fake.calls]
    assert "add_to_cart" in called and "place_order" not in called
    assert any(
        str(a.get("dish_id")) == "D0001" for n, a in fake.calls if n == "add_to_cart"
    )

    # The "No" button asks what they'd like instead and adds nothing.
    fake2 = _FakeMCPClient()
    agent2 = _fake_agent(fake2)
    texts2 = _texts(list(agent2.run("No, I'll choose something else")))
    assert fake2.calls == [], fake2.calls
    assert any("instead" in t for t in texts2)


# --------------------------------------------------------------------------- #
# Fresh-eyes review fixes: honest edit/swap outcomes + rollback, profile-led
# refusal, closed-restaurant removals, parser phrase/boundary tightening,
# quantity bounds, HTTP/MCP layer coverage
# --------------------------------------------------------------------------- #


def test_parse_remove_phrase_and_conflict_boundaries():
    parse_request = _agent_module().parse_request
    # Multi-word removal phrases survive intact.
    assert (
        parse_request("swap the spicy paneer for something less spicy").remove_keyword
        == "spicy paneer"
    )
    assert parse_request("remove the paneer from my cart").remove_keyword == "paneer"
    assert parse_request("remove the paneer and add a dosa").remove_keyword == "paneer"
    assert parse_request("drop the paneer").remove_keyword == "paneer"
    # "drop me a dosa" is a serve request, not a removal.
    assert parse_request("drop me a dosa").remove_keyword is None
    # Conflict keywords are word-boundary matched: no "egg" inside
    # "eggplant"/"eggetarian".
    assert parse_request("order eggplant curry").dish_keyword == "curry"
    assert parse_request("eggetarian biryani please").dish_keyword == "biryani"
    # Alternative intent is anchored to the button/imperative phrasing.
    assert parse_request("Yes, find a safe alternative").find_alternative is True
    assert (
        parse_request("is there an alternative to biryani?").find_alternative is False
    )
    assert parse_request("no alternative, just order a dosa").find_alternative is False


def test_dish_breaks_profile_is_profile_driven():
    agent_mod = _agent_module()

    def breaks(diet, text):
        fake = _FakeMCPClient()
        agent = _fake_agent(fake)
        agent.user = dict(agent.user, diet=diet)
        return agent._dish_breaks_profile(agent_mod.parse_request(text))

    # Jain + a normally-jain-friendly dish word must NOT blanket-refuse;
    # search/filter will only surface jain-friendly variants.
    assert breaks("jain", "jain dosa please") is False
    assert breaks("jain", "jain paneer curry") is False
    # Profile diet drives refusal even without diet words in the message.
    assert breaks("veg", "chicken biryani") is True
    assert breaks("veg", "egg fried rice") is True
    assert breaks("eggetarian", "egg fried rice") is False
    assert breaks("eggetarian", "chicken curry") is True
    assert breaks("nonveg", "chicken biryani") is False
    # ...but an explicit veg request in the message still refuses meat.
    assert breaks("nonveg", "vegetarian chicken biryani") is True
    assert breaks("veg", "paneer curry") is False


def test_add_to_cart_removal_allowed_when_restaurant_closed():
    conn = db.get_conn()
    u, _ = _user("veg", [], "Bengaluru")
    _add_one(u)
    item = commerce.view_cart(u["id"])["items"][0]
    conn.execute(
        "UPDATE restaurants SET is_open=0 WHERE id=?", (item["restaurant_id"],)
    )
    conn.commit()
    try:
        # Adding is still blocked...
        try:
            commerce.add_to_cart(u["id"], item["dish_id"], 1)
            assert False, "adding from a closed restaurant should be blocked"
        except commerce.CommerceError as e:
            assert e.code == "closed"
        # ...but removing (negative quantity) is always allowed.
        cart = commerce.add_to_cart(u["id"], item["dish_id"], -1)
        assert cart["items"] == []
    finally:
        conn.execute(
            "UPDATE restaurants SET is_open=1 WHERE id=?", (item["restaurant_id"],)
        )
        conn.commit()


def test_quantity_bounds_enforced():
    u, _ = _user("veg", [], "Bengaluru")
    _add_one(u)
    dish_id = commerce.view_cart(u["id"])["items"][0]["dish_id"]
    for call in (
        lambda: commerce.add_to_cart(u["id"], dish_id, 10000),
        lambda: commerce.add_to_cart(u["id"], dish_id, -10000),
        lambda: commerce.set_item_quantity(u["id"], dish_id, 10000),
    ):
        try:
            call()
            assert False, "out-of-range quantity should be rejected"
        except commerce.CommerceError as e:
            assert e.code == "invalid_quantity"


def _swap_fake_class(fail_replacement=False):
    class _SwapFake(_FakeMCPClient):
        def call_tool(self, name, args):
            if name == "view_cart":
                self.calls.append((name, dict(args)))
                cart = {
                    "cart_id": "C1",
                    "restaurant_id": "R001",
                    "items": [
                        {
                            "dish_id": "P001",
                            "name": "Paneer Butter Masala",
                            "quantity": 1,
                            "price": 300,
                            "line_total": 300,
                        },
                        {
                            "dish_id": "D0001",
                            "name": "Masala Dosa",
                            "quantity": 2,
                            "price": 200,
                            "line_total": 400,
                        },
                    ],
                    "total": 700,
                    "item_count": 3,
                }
                return {"ok": True, "cart": cart}
            if name == "get_menu":
                self.calls.append((name, dict(args)))
                return {
                    "ok": True,
                    "restaurant": {"id": "R001", "name": "Testaurant"},
                    "dishes": [
                        {
                            "id": "D0001",
                            "name": "Masala Dosa",
                            "veg_type": "veg",
                            "jain_friendly": True,
                            "spice_level": 5,
                            "allergens": [],
                            "price": 200,
                            "rating": 4.5,
                        },
                        {
                            "id": "I0001",
                            "name": "Mild Idli",
                            "veg_type": "veg",
                            "jain_friendly": True,
                            "spice_level": 1,
                            "allergens": [],
                            "price": 120,
                            "rating": 4.9,
                        },
                    ],
                }
            if name == "add_to_cart":
                self.calls.append((name, dict(args)))
                if fail_replacement and args.get("dish_id") == "I0001":
                    return {"ok": False, "error": "restaurant is closed"}
                cart = {
                    "cart_id": "C1",
                    "restaurant_id": "R001",
                    "items": [
                        {
                            "dish_id": "D0001",
                            "name": "Masala Dosa",
                            "quantity": 1,
                            "price": 200,
                            "line_total": 200,
                        }
                    ],
                    "total": 200,
                    "item_count": 1,
                }
                return {"ok": True, "cart": cart}
            return super().call_tool(name, args)

    return _SwapFake


def test_swap_rolls_back_when_replacement_rejected():
    fake = _swap_fake_class(fail_replacement=True)()
    agent = _fake_agent(fake)
    texts = _texts(list(agent.run("swap the dosa for something less spicy")))
    adds = [(a["dish_id"], a["quantity"]) for n, a in fake.calls if n == "add_to_cart"]
    # Remove dosa, replacement rejected, dosa re-added (rollback).
    assert adds == [("D0001", -2), ("I0001", 2), ("D0001", 2)], adds
    joined = " ".join(texts)
    assert "couldn't complete that swap" in joined
    assert "Swapped to a milder option" not in joined


def test_edit_quantity_reports_failure():
    class _FailAddFake(_FakeMCPClient):
        def call_tool(self, name, args):
            if name == "add_to_cart":
                self.calls.append((name, dict(args)))
                return {
                    "ok": False,
                    "error": "it contains your allergen(s) peanut",
                }
            return super().call_tool(name, args)

    fake = _FailAddFake()
    agent = _fake_agent(fake)
    texts = _texts(list(agent.run("make it three")))
    joined = " ".join(texts)
    assert "couldn't update the quantity" in joined
    assert "Updated quantities" not in joined


def test_http_layer_session_and_auth_errors():
    # Optional-dep guarded: needs fastapi (+ real httpx for TestClient).
    # CI installs requirements, so this runs there; lightweight local
    # runs without deps skip instead of failing.
    try:
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app import api as api_module
        from app import genie_api as genie_module
    except Exception:
        return
    app = FastAPI()
    app.include_router(api_module.router)
    app.include_router(genie_module.router)
    client = TestClient(app, raise_server_exceptions=False)

    r = client.post(
        "/api/genie/session",
        json={
            "email": "httplayer@example.com",
            "name": "HTTP Test",
            "password": "pw123456",
            "diet": "veg",
            "allergens": ["peanut"],
            "city": "Bengaluru",
        },
    )
    assert r.status_code == 200, r.text
    token = r.json()["token"]

    # Wrong password on an existing email -> 401 with unified shape.
    r = client.post(
        "/api/genie/session",
        json={"email": "httplayer@example.com", "password": "wrong-password"},
    )
    assert r.status_code == 401
    assert r.json()["detail"]["code"] == "unauthenticated"

    # Unauthenticated REST access -> 401 shape, not a bare string.
    r = client.get("/api/cart")
    assert r.status_code == 401
    assert r.json()["detail"]["code"] == "unauthenticated"

    # Authenticated reads work; unknown menu id -> 404 with code.
    r = client.get(
        "/api/restaurants?city=Bengaluru",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert r.status_code == 200 and r.json()
    r = client.get("/api/menu/R999nope", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 404
    assert r.json()["detail"]["code"] == "not_found"


def test_mcp_tool_functions_error_shapes():
    # Optional-dep guarded: needs the mcp package (installed in CI).
    try:
        from types import SimpleNamespace

        from app import mcp_server
    except Exception:
        return
    _u, token = _user("veg", [], "Bengaluru")
    ctx = SimpleNamespace(headers={"authorization": f"Bearer {token}"})

    bad = mcp_server.get_menu(ctx, "R999nope")
    assert bad["ok"] is False and bad["code"] == "not_found"

    good = mcp_server.get_menu(ctx, "R001")
    assert good["restaurant"]["id"] == "R001" and good["dishes"]

    found = mcp_server.search_restaurants(ctx, city="Bengaluru", limit=2)
    assert found["count"] >= 1 and found["restaurants"]

    denied = mcp_server.search_restaurants(SimpleNamespace(headers={}), city="X")
    assert denied["ok"] is False and denied["code"] == "unauthenticated"


# --------------------------------------------------------------------------- #
# Run directly
# --------------------------------------------------------------------------- #

if __name__ == "__main__":
    fns = [
        v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)
    ]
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
