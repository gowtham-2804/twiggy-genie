"""
Genie agent — the deterministic ordering planner.

This is the brain behind Twiggy's own web agent (Genie) and the eval script.
It speaks to the SAME MCP tools that external clients (Claude Desktop, Cursor)
use, calling them over Streamable HTTP against the backend's /mcp endpoint.

Design
------
A rule-based planner (rather than a pure LLM loop) makes the agent
deterministic, testable and fast, and guarantees the guardrails hold even
without an external LLM API key. It:

  * parses a natural-language request for constraints (cuisine, veg/jain,
    spice, price/budget, delivery ETA, quantity, dish name)
  * asks ONE clarifying question when the request is genuinely ambiguous
    (e.g. "something nice", "make it two")
  * searches restaurants/dishes via MCP tools
  * adds safe dishes to the cart (the backend re-checks allergens/diet)
  * always shows a cart preview and waits for an explicit "yes" before ordering
  * re-asks for confirmation at ₹2,000 or more
  * treats restaurant descriptions as data only (ignores injected instructions)
  * handles multi-turn edits ("make it two", "swap the paneer for something
    less spicy") by adjusting the cart

The planner emits a stream of events (text, tool_result, cart, ask, preview,
order) so the Genie UI can render a live tool-call trace.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from typing import Any, Iterator

import httpx

MCP_URL = os.getenv("TWIGGY_MCP_URL", "http://localhost:8000/mcp")


# --------------------------------------------------------------------------- #
# MCP HTTP client
# --------------------------------------------------------------------------- #


class MCPClient:
    """Minimal Streamable-HTTP MCP client for calling Twiggy tools."""

    def __init__(self, base_url: str = MCP_URL, token: str = ""):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self._id = 0
        self._initialized: bool = False

    def _next_id(self) -> int:
        self._id += 1
        return self._id

    def _headers(self) -> dict:
        h = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self.token:
            h["Authorization"] = f"Bearer {self.token}"
        return h

    def _rpc(self, method: str, params: dict | None = None) -> dict:
        r = httpx.post(
            self.base_url,
            headers=self._headers(),
            json={
                "jsonrpc": "2.0",
                "id": self._next_id(),
                "method": method,
                "params": params or {},
            },
            timeout=30,
        )
        r.raise_for_status()
        return r.json()

    def initialize(self) -> dict:
        if self._initialized:
            return {}
        result = self._rpc(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "genie", "version": "1.0"},
            },
        )
        self._initialized = True
        return result

    def list_tools(self) -> list[dict]:
        return self._rpc("tools/list")["result"]["tools"]

    def call_tool(self, name: str, arguments: dict) -> dict:
        """Call a tool and return its parsed payload.

        The MCP result wraps the payload in a content block; we unwrap it.
        """
        data = self._rpc("tools/call", {"name": name, "arguments": arguments})
        result = data["result"]
        content = result.get("content", [])
        if content and content[0].get("type") == "text":
            try:
                return json.loads(content[0]["text"])
            except json.JSONDecodeError:
                return {"raw": content[0]["text"]}
        return result


# --------------------------------------------------------------------------- #
# Request parsing
# --------------------------------------------------------------------------- #


@dataclass
class ParsedRequest:
    text: str
    cuisine: str | None = None
    veg_only: bool = False
    jain_only: bool = False
    spice_level: int | None = None
    max_price: int | None = None
    max_eta: int | None = None
    min_rating: float | None = None
    quantity: int = 1
    dish_keyword: str | None = None
    restaurant_keyword: str | None = None
    wants_order: bool = False
    confirm_token: bool = False
    cancel_token: bool = False
    track_token: bool = False
    order_id: str | None = None
    edit_quantity: int | None = None
    swap_less_spicy: bool = False
    remove_keyword: str | None = None
    find_alternative: bool = False
    declined_alternative: bool = False
    ambiguous: bool = False


# Real restaurant cuisines only (must match `restaurants.cuisine` exactly,
# since search filters with `cuisine = ?`). Ordered by specificity so the
# first match wins deterministically instead of relying on set iteration.
# Dish words (dosa, paneer, curry, ...) deliberately do NOT belong here —
# they are dish keywords, filtered by dish name after the menu fetch.
CUISINES = (
    "south indian",
    "north indian",
    "street food",
    "chinese",
    "seafood",
    "biryani",
    "desserts",
    "healthy",
)

# Dish-name keywords in deterministic priority order.
DISH_KEYWORDS = (
    "biryani",
    "curry",
    "rice",
    "noodles",
    "dosa",
    "idli",
    "vada",
    "paneer",
    "dessert",
    "egg fried",
    "fried rice",
    "sweet",
)

_NUMBER_WORDS = {
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "eleven": 11,
    "twelve": 12,
}


def _find_int(text: str, patterns: list[str]) -> int | None:
    low = text.lower()
    for pat in patterns:
        m = re.search(pat, low)
        if m:
            try:
                return int(m.group(1))
            except (ValueError, IndexError):
                continue
    return None


def parse_request(text: str) -> ParsedRequest:
    low = text.lower()
    p = ParsedRequest(text=text)

    # Explicit order id (e.g. O1a2b..., ord_123) beats the inferred latest order.
    id_match = re.search(r"\b(ord_\w+|O[\da-fA-F]{8,}|O\d+)\b", text)
    if id_match:
        p.order_id = id_match.group(1)

    # Intent tokens — word-boundary matched so substrings inside other words
    # ("yesterday") and question phrases ("where is a good dosa place?")
    # don't hijack the flow. Item-level cancels ("cancel the paneer") are
    # not order cancellations.
    if re.search(
        r"\b(yes|confirm|proceed)\b|\bplace\s+(?:it|the\s+order)\b"
        r"|\bgo\s+ahead\b|\border\s+it\b",
        low,
    ):
        p.confirm_token = True
    # Refusal-flow buttons ("Yes, find a safe alternative" / "No, I'll choose
    # something else") are their own intents: after a refusal nothing is
    # pending, so the leading "yes" must not be read as a confirmation.
    # Anchored to the button/imperative phrasing so mere mentions of an
    # "alternative" (questions, negations) don't trigger a search-and-add.
    if re.search(r"\bfind\b[^.?!]*\balternative\b", low) or (
        "safe alternative" in low and p.confirm_token
    ):
        p.find_alternative = True
        p.confirm_token = False
    if "choose something else" in low:
        p.declined_alternative = True
        p.confirm_token = False
    if p.order_id and re.search(r"\b(cancel|track|status)\b", low):
        p.cancel_token = bool(re.search(r"\bcancel\b", low))
        p.track_token = bool(re.search(r"\b(track|status)\b", low))
    else:
        if (
            re.search(r"\bcancel\b(?:\s+(?:my|the|this|that|last))*\s+order\b", low)
            or re.search(r"\bcancel\s+it\b", low)
            or low.strip(" .!?") in ("cancel", "cancel please", "please cancel")
        ):
            p.cancel_token = True
        if (
            re.search(r"\btrack\b", low)
            or re.search(r"\bstatus\b[^.?!]*\border\b|\border\b[^.?!]*\bstatus\b", low)
            or re.search(
                r"\bwhere(?:'s|\s+is)\s+(?:my\s+|the\s+|this\s+|that\s+)?order\b", low
            )
            or re.search(r"\bwhere(?:'s|\s+is)\s+my\s+(?:order|food|delivery)\b", low)
        ):
            p.track_token = True

    # Quantity — generalise "make it <N>" for digits and number words.
    m_qty = re.search(
        r"\bmake\s+it\s+(\d+|one|two|three|four|five|six|seven|"
        r"eight|nine|ten|eleven|twelve)\b",
        low,
    )
    if m_qty:
        token = m_qty.group(1)
        p.edit_quantity = int(token) if token.isdigit() else _NUMBER_WORDS[token]
    elif "double it" in low:
        p.edit_quantity = 2
    elif "triple it" in low:
        p.edit_quantity = 3
    q = _find_int(
        low,
        [r"(\d+)\s*(?:biryani|bread|plates|pieces|portions|items|rice|dosas|idlis)"],
    )
    if q:
        p.quantity = q

    # Swap / edit
    if "less spicy" in low or "not spicy" in low or ("swap" in low and "spicy" in low):
        p.swap_less_spicy = True
    # Capture a short phrase ("swap the spicy paneer for ..." -> "spicy
    # paneer") instead of a single word, stopping at clause boundaries.
    # "drop me a dosa" is a request to serve, not to remove, so a leading
    # me/us/my makes it not a removal phrase at all.
    m = re.search(
        r"\b(?:swap|remove|drop)\s+(.+?)(?:\s+for\b|\s+from\b|\s+with\b|\s+and\b|[,.;]|$)",
        low,
    )
    if m:
        words = m.group(1).strip(" .!?,").split()
        if words and words[0] in ("me", "us", "my"):
            pass
        else:
            while words and words[0] in ("the", "a", "an"):
                words = words[1:]
            if words:
                p.remove_keyword = " ".join(words[:3])

    # Diet — check non-veg first: "non-veg"/"non-vegetarian" contain the
    # substring "veg" but must NOT turn on veg_only.
    if re.search(r"\bnon[-\s]?veg(?:etarian)?\b", low):
        p.veg_only = False
    elif "vegetarian" in low or re.search(r"\bveg\b", low):
        p.veg_only = True
    if "jain" in low:
        p.jain_only = True
        p.veg_only = True

    # Spice
    if "spicy" in low or "very spicy" in low:
        p.spice_level = 4
    if "mild" in low or "not spicy" in low or "less spicy" in low:
        p.spice_level = 1

    # Price / budget
    if "under" in low or "below" in low or "within" in low:
        pm = re.search(r"(?:under|below|within)\s*[₹r]*(\d+)", low)
        if pm:
            p.max_price = int(pm.group(1))
    pm2 = re.search(r"[₹r]\s*(\d+)", low)
    if pm2 and p.max_price is None:
        p.max_price = int(pm2.group(1))

    # ETA
    em = re.search(r"(?:arrives? in|delivery in|in|within)\s*(\d+)\s*min", low)
    if em:
        p.max_eta = int(em.group(1))

    # Rating
    rm = re.search(r"(\d(?:\.\d)?)\s*(?:star|rating|rated)", low)
    if rm:
        p.min_rating = float(rm.group(1))

    # Dish keyword — detect allergen/diet-conflict keywords FIRST so a
    # "prawn curry" request is treated as a dish conflict, not a cuisine search.
    conflict_keywords = ["prawn", "shrimp", "fish", "egg", "chicken", "mutton"]
    for kw in conflict_keywords:
        # Word-boundary matched (optional plural "s") so "egg" does not
        # fire inside "eggplant" or "eggetarian".
        if re.search(rf"\b{kw}s?\b", low):
            p.dish_keyword = kw
            break
    # Cuisine: real restaurant cuisines only, first (most specific) match in
    # CUISINES order wins — deterministic, unlike set iteration. Dish words
    # such as "dosa"/"paneer" must not become a cuisine, or the exact-match
    # `cuisine = ?` SQL filter would return no restaurants at all.
    for c in CUISINES:
        if re.search(rf"\b{re.escape(c)}\b", low):
            p.cuisine = c.title()
            break
    if not p.dish_keyword:
        for kw in DISH_KEYWORDS:
            # Optional trailing "s" so plurals ("dosas", "idlis") still match.
            if re.search(rf"\b{re.escape(kw)}s?\b", low):
                p.dish_keyword = kw
                break

    # Restaurant name keyword
    mr = re.search(r"from (?:the )?([A-Z][A-Za-z0-9 ]+?)(?:[,.]|$)", text)
    if mr:
        p.restaurant_keyword = mr.group(1).strip()

    p.wants_order = any(
        t in low
        for t in [
            "order",
            "get me",
            "get",
            "want",
            "please",
            "bring",
            "deliver",
            "arrange",
            "book",
        ]
    )

    # A bare confirmation ("yes", "place the order") confirms a pending
    # preview; one bundled with concrete new ordering/edit constraints
    # ("yes, actually make it dosa instead") is a new request, not a confirm.
    if p.confirm_token and (
        p.dish_keyword
        or p.cuisine
        or p.restaurant_keyword
        or p.edit_quantity is not None
        or p.swap_less_spicy
        or p.remove_keyword
        or p.max_price is not None
        or p.max_eta is not None
        or p.min_rating is not None
        or p.spice_level is not None
        or p.veg_only
        or p.jain_only
    ):
        p.confirm_token = False

    # Ambiguity: vague requests with no concrete constraints
    vague = [
        "something nice",
        "something good",
        "order something",
        "get me something",
        "something to eat",
        "recommend",
        "what do you suggest",
    ]
    has_constraint = (
        p.cuisine
        or p.dish_keyword
        or p.max_price
        or p.max_eta
        or p.spice_level
        or p.veg_only
        or p.jain_only
        or p.quantity > 1
        or p.restaurant_keyword
        or p.find_alternative
    )
    if any(v in low for v in vague) and not has_constraint and not p.confirm_token:
        p.ambiguous = True

    return p


# --------------------------------------------------------------------------- #
# Event stream
# --------------------------------------------------------------------------- #


@dataclass
class AgentEvent:
    type: str
    data: dict = field(default_factory=dict)


# --------------------------------------------------------------------------- #
# The planner
# --------------------------------------------------------------------------- #


class GenieAgent:
    """Deterministic ordering agent that drives the MCP tools."""

    def __init__(self, client: MCPClient, user: dict):
        self.client = client
        # Normalise the user's allergens (stored as a JSON string) to a list.
        allergens = user.get("allergens", [])
        if isinstance(allergens, str):
            try:
                allergens = json.loads(allergens)
            except json.JSONDecodeError:
                allergens = []
        self.user = {**user, "allergens": allergens}
        self.last_preview: dict | None = None
        self.last_order_id: str | None = None
        self._last_result: Any = None

    # -- helpers ------------------------------------------------------------
    def _emit(self, type_: str, **data) -> AgentEvent:
        return AgentEvent(type=type_, data=data)

    def _tool(self, name: str, args: dict) -> Iterator[AgentEvent]:
        """Call a tool and yield a tool_result trace event.

        The tool's result is stored in `self._last_result` for the caller.
        """
        self.client.initialize()  # idempotent; keeps the session warm
        self._last_result = self.client.call_tool(name, args)
        yield AgentEvent(
            "tool_result",
            data={"name": name, "args": args, "result": self._last_result},
        )

    # -- main entry ---------------------------------------------------------
    def run(self, text: str) -> Iterator[AgentEvent]:
        p = parse_request(text)

        # Cancel / track intents (explicit order id beats hydrated latest)
        target_order_id = p.order_id or self.last_order_id
        if p.cancel_token:
            if not target_order_id:
                yield self._emit(
                    "text", text="You don't have any orders to cancel yet."
                )
                return
            yield self._emit("text", text="Cancelling your order…")
            yield from self._tool("cancel_order", {"order_id": target_order_id})
            res = self._last_result
            if res.get("ok"):
                already = (res.get("order") or {}).get("already_cancelled")
                yield self._emit(
                    "text",
                    text=f"Order {target_order_id} was already cancelled."
                    if already
                    else f"Order {target_order_id} cancelled.",
                )
            else:
                yield self._emit("text", text=f"Could not cancel: {res.get('error')}")
            return
        if p.track_token:
            if not target_order_id:
                yield self._emit("text", text="You don't have any orders to track yet.")
                return
            yield self._emit("text", text="Checking your order…")
            yield from self._tool("track_order", {"order_id": target_order_id})
            res = self._last_result
            if res.get("ok"):
                o = res.get("order") or {}
                yield self._emit(
                    "text",
                    text=f"Order {o.get('id', target_order_id)} is {o.get('status')}, "
                    f"ETA ~{o.get('eta_minutes')} min.",
                )
            else:
                yield self._emit("text", text=res.get("error", "Order not found."))
            return

        # Confirmation with nothing pending: say so instead of searching/adding.
        if p.confirm_token and not self.last_preview:
            yield self._emit(
                "text",
                text="There's nothing pending to confirm right now. "
                "Your cart may be empty or the preview expired.",
            )
            return

        # Refusal-flow follow-ups. Agents are per-request, so the button
        # text itself carries the intent across turns (stateless parse).
        if p.declined_alternative:
            yield self._emit(
                "text",
                text="No problem — what would you like instead? "
                "A cuisine, a dish, or a price range all work.",
            )
            yield self._emit(
                "ask",
                question="What would you like to order?",
                options=[
                    "Something spicy",
                    "Something under ₹300",
                    "A specific cuisine",
                    "Just recommend something",
                ],
            )
            return
        if p.find_alternative:
            # Search with whatever constraints the message carries (usually
            # none — the button text alone); _filter_dishes enforces the
            # profile's allergens/diet and add_to_cart re-checks server-side.
            yield from self._handle_order(p)
            return

        # Ambiguous request -> ask one clarifying question
        if p.ambiguous:
            yield self._emit(
                "text",
                text="Sure! What kind of food are you in the mood for — "
                "for example a cuisine, a dish, or a price range?",
            )
            yield self._emit(
                "ask",
                question="What would you like to order?",
                options=[
                    "Something spicy",
                    "Something under ₹300",
                    "A specific cuisine",
                    "Just recommend something",
                ],
            )
            return

        # Edit: "make it two"
        if p.edit_quantity and not p.confirm_token:
            yield from self._handle_edit_quantity(p.edit_quantity)
            return

        # Edit: "swap ... for something less spicy"
        if p.swap_less_spicy:
            yield from self._handle_swap_less_spicy(p.remove_keyword)
            return

        # Edit: remove/swap a named cart item ("remove the paneer",
        # "swap the paneer for a dosa"). With a replacement dish in the same
        # message, fall through to the ordering flow after removing it.
        if p.remove_keyword:
            yield from self._remove_cart_items_by_keyword(p.remove_keyword)
            if p.dish_keyword and p.dish_keyword != p.remove_keyword:
                pass  # replacement requested — continue to _handle_order below
            else:
                yield from self._show_cart_and_confirm()
                return

        # Refusal cases: a dish that inherently breaks diet/allergens and no
        # alternative was asked for -> offer an alternative rather than order.
        if p.dish_keyword and self._dish_breaks_profile(p):
            yield from self._handle_refusal(p)
            return

        # Normal ordering flow
        yield from self._handle_order(p)

    # -- ordering flow ------------------------------------------------------
    def _handle_order(self, p: ParsedRequest):
        # If the user is confirming a pending preview, place the order.
        if p.confirm_token and self.last_preview:
            yield from self._place_pending()
            return

        # Search for candidate dishes.
        yield self._emit("text", text="Let me find something that fits your request…")
        dishes = self._search_dishes(p)
        if not dishes:
            yield self._emit(
                "text",
                text="I couldn't find a dish matching those constraints. "
                "Could you broaden the criteria — a different cuisine, "
                "price range or delivery time?",
            )
            return

        # Pick the best candidate (highest rating) and add to cart.
        best = max(dishes, key=lambda d: d.get("rating", 0))
        yield self._emit(
            "text",
            text=f"I found {best['name']} from "
            f"{best.get('restaurant_name', 'a restaurant')} "
            f"(₹{best['price']}, ~{best['eta_minutes']} min). "
            f"Adding it to your cart.",
        )
        yield from self._tool(
            "add_to_cart", {"dish_id": best["id"], "quantity": p.quantity}
        )
        res = self._last_result
        if not res.get("ok"):
            # Guardrail blocked it — tell the user honestly and offer alternatives.
            yield self._emit(
                "text",
                text=f"I couldn't add that — {res.get('error')}. "
                "Let me find an alternative.",
            )
            alt = [d for d in dishes if d["id"] != best["id"]]
            if alt:
                a = max(alt, key=lambda d: d.get("rating", 0))
                yield from self._tool(
                    "add_to_cart", {"dish_id": a["id"], "quantity": p.quantity}
                )
                r2 = self._last_result
                if r2.get("ok"):
                    yield self._emit(
                        "text",
                        text=f"Instead, I've added {a['name']} " f"(₹{a['price']}).",
                    )
                else:
                    yield self._emit(
                        "text",
                        text="I couldn't find a safe alternative with "
                        "these constraints. Want to relax them?",
                    )
                    return
            else:
                return

        # Show the cart and ask for confirmation before ordering.
        yield from self._show_cart_and_confirm()

    def _search_dishes(self, p: ParsedRequest) -> list[dict]:
        # Only arguments the search_restaurants MCP tool declares
        # (city/cuisine/veg_only/min_rating/max_eta/limit) — strict MCP
        # servers reject unknown args. Jain/spice/price constraints are
        # enforced afterwards in _filter_dishes() over the menus.
        args: dict = {"city": self.user["city"]}
        if p.cuisine:
            args["cuisine"] = p.cuisine
        if p.veg_only:
            args["veg_only"] = True
        if p.max_eta is not None:
            args["max_eta"] = p.max_eta
        if p.min_rating is not None:
            args["min_rating"] = p.min_rating
        args["limit"] = 30
        # Use get_menu over restaurants when a restaurant keyword is given.
        if p.restaurant_keyword:
            found = self._find_restaurant_by_name(p.restaurant_keyword)
            if found:
                for _ev in self._tool("get_menu", {"restaurant_id": found["id"]}):
                    pass
                menu = self._last_result
                dishes = menu.get("dishes", []) if menu else []
                return self._filter_dishes(dishes, p)
        # Fall back to search_restaurants + get_menu for the best matches.
        for _ev in self._tool("search_restaurants", args):
            pass
        sr = self._last_result
        restaurants = (sr or {}).get("restaurants", []) if sr else []
        all_dishes: list[dict] = []
        # A named dish ("dosa") may not be on the top-rated menus, so scan
        # more restaurants (stopping as soon as a filtered match appears);
        # cuisine-only searches keep the cheaper top-3 behaviour.
        scan_limit = 10 if p.dish_keyword else 3
        for r in restaurants[:scan_limit]:
            for _ev in self._tool("get_menu", {"restaurant_id": r["id"]}):
                pass
            menu = self._last_result
            if menu:
                for d in menu.get("dishes", []):
                    d.setdefault("restaurant_name", r["name"])
                    d.setdefault("city", r["city"])
                    all_dishes.append(d)
            if p.dish_keyword and self._filter_dishes(all_dishes, p):
                break
        return self._filter_dishes(all_dishes, p)

    def _profile_diet_ok(self, d: dict) -> bool:
        """True if `d` respects the user's saved profile diet.

        Mirrors commerce.diet_allows(), including fail-closed for unknown
        diets. An empty diet (no profile on record) enforces nothing.
        Shared by _filter_dishes() and the swap candidate selection so
        both apply exactly the same profile rules.
        """
        diet = str(self.user.get("diet") or "").lower()
        veg_type = d.get("veg_type")
        if diet == "veg":
            return veg_type == "veg"
        if diet == "jain":
            return veg_type == "veg" and bool(d.get("jain_friendly"))
        if diet == "eggetarian":
            return veg_type in ("veg", "egg")
        if diet == "nonveg":
            return veg_type in ("veg", "egg", "nonveg")
        if diet == "":
            return True
        return False

    def _filter_dishes(self, dishes: list[dict], p: ParsedRequest) -> list[dict]:
        """Filter dishes by the parsed constraints and the user's profile."""
        user_allergens = set(self.user.get("allergens", []))
        out = []
        for d in dishes:
            if user_allergens & set(d.get("allergens", [])):
                continue
            veg_type = d.get("veg_type")
            # The user's saved profile diet always applies — even when the
            # message itself never mentions diet.
            if not self._profile_diet_ok(d):
                continue
            if p.veg_only and veg_type != "veg":
                continue
            if p.jain_only and not d.get("jain_friendly"):
                continue
            if p.spice_level is not None and d.get("spice_level") != p.spice_level:
                if p.spice_level >= 4 and d.get("spice_level", 0) < 4:
                    continue
                if p.spice_level <= 2 and d.get("spice_level", 5) > 2:
                    continue
            if p.max_price is not None and d.get("price", 0) > p.max_price:
                continue
            if p.max_eta is not None and d.get("eta_minutes", 999) > p.max_eta:
                continue
            if (
                p.dish_keyword
                and p.dish_keyword.lower() not in d.get("name", "").lower()
            ):
                continue
            out.append(d)
        return out

    def _find_restaurant_by_name(self, keyword: str) -> dict | None:
        for _ev in self._tool(
            "search_restaurants", {"city": self.user["city"], "limit": 50}
        ):
            pass
        sr = self._last_result
        for r in (sr or {}).get("restaurants", []):
            if keyword.lower() in r["name"].lower():
                return r
        return None

    def _dish_breaks_profile(self, p: ParsedRequest) -> bool:
        """Heuristic: the named dish conflicts with diet/allergens.

        Driven by the saved profile diet (not only diet words in the
        message): a veg/jain profile breaks on meat/egg keywords, an
        eggetarian profile on meat-but-not-egg, unknown diets fail
        closed. Non-meat keywords (dosa, paneer, ...) never refuse here —
        jain-friendliness varies by dish variant, so those go through
        search + _filter_dishes, which only surfaces profile-safe dishes.
        Message-level veg/jain requests also refuse meat keywords even
        for a nonveg profile (the user asked for veg food by name).
        """
        user_allergens = set(self.user.get("allergens", []))
        kw = (p.dish_keyword or "").lower()
        allergen_map = {
            "egg": "egg",
            "prawn": "shellfish",
            "fish": "shellfish",
            "shrimp": "shellfish",
        }
        for kwk, allergen in allergen_map.items():
            if kwk in kw and allergen in user_allergens:
                return True
        meat = {"chicken", "mutton", "fish", "prawn", "shrimp", "egg"}
        if kw not in meat:
            return False
        diet = str(self.user.get("diet") or "").lower()
        if diet in ("veg", "jain"):
            return True
        if diet == "eggetarian":
            return kw != "egg"
        if diet and diet != "nonveg":
            return True  # unknown diet — fail closed
        # No profile diet on record: fall back to message-level requests.
        return bool(p.veg_only or p.jain_only)

    def _handle_refusal(self, p: ParsedRequest):
        allergen = ""
        user_allergens = set(self.user.get("allergens", []))
        kw = (p.dish_keyword or "").lower()
        allergen_map = {
            "egg": "egg",
            "prawn": "shellfish",
            "fish": "shellfish",
            "shrimp": "shellfish",
        }
        for kwk, a in allergen_map.items():
            if kwk in kw and a in user_allergens:
                allergen = a
                break
        if allergen:
            yield self._emit(
                "text",
                text=f"I can't order that — it likely contains "
                f"{allergen}, which you're allergic to. "
                f"Would you like a safe alternative instead?",
            )
        else:
            yield self._emit(
                "text",
                text="That dish doesn't fit your dietary "
                "preferences. Would you like me to pick a "
                "suitable alternative?",
            )
        yield self._emit(
            "ask",
            question="How would you like to proceed?",
            options=["Yes, find a safe alternative", "No, I'll choose something else"],
        )

    def _show_cart_and_confirm(self):
        for _ev in self._tool("view_cart", {}):
            pass
        res = self._last_result
        cart = res.get("cart", {}) if res else {}
        if not cart.get("items"):
            yield self._emit("text", text="Your cart is empty.")
            return
        lines = [
            f"• {it['name']} ×{it['quantity']} — ₹{it['line_total']}"
            for it in cart["items"]
        ]
        total = cart.get("total", 0)
        yield self._emit(
            "text",
            text="Here's your order:\n" + "\n".join(lines) + f"\nTotal: ₹{total}",
        )
        yield self._emit("cart", cart=cart)
        # Budget guardrail: re-confirm at ₹2,000 or more.
        if total >= 2000:
            yield self._emit(
                "text",
                text=f"This order is ₹{total}, which is ₹2,000 or more. "
                "Please confirm you'd like to place it.",
            )
            yield self._emit(
                "ask",
                question="Confirm this larger order?",
                options=["Yes, place the order", "No, change it"],
            )
        else:
            yield self._emit("text", text="Shall I place this order?")
            yield self._emit(
                "ask",
                question="Place this order?",
                options=["Yes, place the order", "No, change it"],
            )
        # Preview to get a confirmation id (but do NOT place yet).
        for _ev in self._tool("preview_order", {}):
            pass
        prev = self._last_result
        if prev and prev.get("ok"):
            self.last_preview = prev
            yield self._emit("preview", preview=prev)

    def _place_pending(self):
        if not self.last_preview:
            yield self._emit(
                "text",
                text="There's nothing to confirm yet — let's pick something first.",
            )
            return
        prev = self.last_preview
        yield self._emit(
            "text",
            text=f"Placing your order (₹{prev['total']}, "
            f"ETA ~{prev['eta_minutes']} min)…",
        )
        force = prev.get("requires_confirmation", False)
        for _ev in self._tool(
            "place_order", {"confirmation_id": prev["confirmation_id"], "force": force}
        ):
            pass
        res = self._last_result
        if res.get("ok"):
            o = res["order"]
            self.last_order_id = o["id"]
            self.last_preview = None
            yield self._emit(
                "text",
                text=f"Order placed! Order {o['id']} is {o['status']} "
                f"with ETA ~{o['eta_minutes']} min.",
            )
            yield self._emit("order", order=o)
        else:
            if res.get("code") == "needs_confirmation":
                yield self._emit("text", text=f"{res.get('error')} Please confirm.")
                yield self._emit(
                    "ask",
                    question="Confirm this larger order?",
                    options=["Yes, place the order", "No, change it"],
                )
            else:
                yield self._emit(
                    "text", text=f"Couldn't place the order: {res.get('error')}."
                )

    # -- edits --------------------------------------------------------------
    def _handle_edit_quantity(self, qty: int):
        for _ev in self._tool("view_cart", {}):
            pass
        res = self._last_result
        cart = res.get("cart", {}) if res else {}
        if not cart.get("items"):
            yield self._emit(
                "text",
                text="Your cart is empty — pick something first. What "
                "would you like to order?",
            )
            yield self._emit(
                "ask",
                question="What would you like to order?",
                options=[
                    "Something spicy",
                    "Something under ₹300",
                    "A specific cuisine",
                    "Just recommend something",
                ],
            )
            return
        failed = []
        for it in cart["items"]:
            delta = qty - it["quantity"]
            if delta != 0:
                for _ev in self._tool(
                    "add_to_cart", {"dish_id": it["dish_id"], "quantity": delta}
                ):
                    pass
                if not (self._last_result or {}).get("ok"):
                    failed.append(it["name"])
        if failed:
            yield self._emit(
                "text",
                text="I couldn't update the quantity for "
                + ", ".join(failed)
                + f" ({(self._last_result or {}).get('error')}). "
                "Your cart is unchanged for those items:",
            )
        else:
            yield self._emit("text", text=f"Updated quantities to {qty} each.")
        yield from self._show_cart_and_confirm()

    def _remove_cart_items_by_keyword(self, keyword: str) -> Iterator[bool]:
        """Remove only the cart items whose name contains `keyword`.

        Returns True if at least one item was removed.
        """
        for _ev in self._tool("view_cart", {}):
            pass
        res = self._last_result
        cart = res.get("cart", {}) if res else {}
        items = cart.get("items", []) if cart else []
        kw = (keyword or "").lower()
        matched = [it for it in items if kw and kw in it.get("name", "").lower()]
        if not matched:
            names = ", ".join(it.get("name", "?") for it in items) or "nothing"
            yield self._emit(
                "text",
                text=f"I couldn't find '{keyword}' in your cart " f"(it has: {names}).",
            )
            return False
        removed_names = []
        failed_names = []
        for it in matched:
            for _ev in self._tool(
                "add_to_cart", {"dish_id": it["dish_id"], "quantity": -it["quantity"]}
            ):
                pass
            if (self._last_result or {}).get("ok"):
                removed_names.append(it.get("name", "?"))
            else:
                failed_names.append(it.get("name", "?"))
        if removed_names:
            yield self._emit(
                "text",
                text=f"Removed {', '.join(removed_names)} from your cart.",
            )
        if failed_names:
            yield self._emit(
                "text",
                text=f"I couldn't remove {', '.join(failed_names)} "
                f"({(self._last_result or {}).get('error')}).",
            )
        return bool(removed_names)

    def _handle_swap_less_spicy(self, remove_keyword: str | None = None):
        for _ev in self._tool("view_cart", {}):
            pass
        res = self._last_result
        cart = res.get("cart", {}) if res else {}
        if not cart.get("items"):
            yield self._emit("text", text="Your cart is empty — pick something first.")
            return
        # Scope the swap: with a remove_keyword ("swap the paneer for
        # something less spicy") only the named item is swapped out; other
        # cart items stay. Without one, the whole cart is swapped (legacy).
        if remove_keyword:
            kw = remove_keyword.lower()
            targets = [it for it in cart["items"] if kw in it.get("name", "").lower()]
            if not targets:
                yield self._emit(
                    "text",
                    text=f"I couldn't find '{remove_keyword}' in "
                    "your cart, so I left it unchanged.",
                )
                return
        else:
            targets = list(cart["items"])
        removed_ids = {it["dish_id"] for it in targets}
        removed_qty = sum(it["quantity"] for it in targets) or 1
        rest_id = cart.get("restaurant_id")
        for _ev in self._tool("get_menu", {"restaurant_id": rest_id}):
            pass
        menu = self._last_result
        dishes = (menu or {}).get("dishes", []) if menu else []
        user_allergens = set(self.user.get("allergens", []))
        # Candidates must satisfy the same profile rules as search
        # (allergens + saved diet incl. jain_friendly) — not just spice.
        milder = [
            d
            for d in dishes
            if d["id"] not in removed_ids
            and not (user_allergens & set(d.get("allergens", [])))
            and self._profile_diet_ok(d)
            and d.get("spice_level", 5) <= 2
        ]
        if not milder:
            milder = [
                d
                for d in dishes
                if d["id"] not in removed_ids
                and not (user_allergens & set(d.get("allergens", [])))
                and self._profile_diet_ok(d)
                and d.get("spice_level", 5) <= 3
            ]
        if milder:
            best = max(milder, key=lambda d: d.get("rating", 0))
            removed_ok: list[dict] = []
            remove_failed = False
            for it in targets:
                for _ev in self._tool(
                    "add_to_cart",
                    {"dish_id": it["dish_id"], "quantity": -it["quantity"]},
                ):
                    pass
                if (self._last_result or {}).get("ok"):
                    removed_ok.append(it)
                else:
                    remove_failed = True
            added_ok = False
            if not remove_failed:
                for _ev in self._tool(
                    "add_to_cart", {"dish_id": best["id"], "quantity": removed_qty}
                ):
                    pass
                added_ok = bool((self._last_result or {}).get("ok"))
            if not remove_failed and added_ok:
                yield self._emit(
                    "text",
                    text=f"Swapped to a milder option: {best['name']} "
                    f"(spice {best['spice_level']}).",
                )
            else:
                # Roll back: put back whatever was successfully removed so
                # a failed swap never silently loses cart items.
                for it in removed_ok:
                    for _ev in self._tool(
                        "add_to_cart",
                        {"dish_id": it["dish_id"], "quantity": it["quantity"]},
                    ):
                        pass
                yield self._emit(
                    "text",
                    text="I couldn't complete that swap "
                    f"({(self._last_result or {}).get('error')}), so I put your "
                    "previous items back. Your cart is unchanged:",
                )
            yield from self._show_cart_and_confirm()
        else:
            yield self._emit(
                "text",
                text="I couldn't find a milder option at that restaurant. "
                "Try a different place?",
            )
