# Architecture — Twiggy Genie

## Goals

A user should be able to say *"order something spicy under ₹300 that arrives in
30 minutes, no peanuts, I'm vegetarian"* in **any** MCP-capable assistant or in
Twiggy's own chat, and the agent should get it right, safely, every time.

Three deliverables share one backend:

1. **Twiggy Commerce API** — catalogue, carts, orders, lifecycle simulator.
2. **Twiggy MCP server** — remote, authenticated, per-user MCP tools.
3. **Genie** — Twiggy's web agent, using the same MCP tools.

## High-level design

```
                         ┌──────────────────────────────────────────────┐
   MCP client            │            Twiggy backend (FastAPI)           │
   (Claude/Cursor/       │                                              │
   Inspector)  ──MCP──► │  /mcp        MCP tools (Streamable HTTP)      │
                         │                                              │
   Genie web app ──SSE─► │  /api/genie  streaming chat (Genie agent)   │
                         │                                              │
                         │  /api/...   REST commerce API               │
                         │                                              │
                         │  SQLite (seeded) + order-status simulator   │
                         └─────────────────────┬──────────────────────┘
                                               │
                              GenieAgent calls the SAME MCP tools
                              (over Streamable HTTP, per-user token)
```

**Key decision:** the Genie agent is not a separate code path with its own
rules. It is a planner that calls the **same MCP tools** an external client
calls, over the same Streamable HTTP endpoint. Therefore the guardrails are
enforced in exactly one place — the commerce service — and every client
(Genie, Claude, Cursor, the eval harness) gets identical, safe behavior.

## Components

### 1. Data layer (`db.py`)

SQLite with an explicit, inspectable schema. Tables: `users`, `tokens`,
`restaurants`, `dishes`, `carts`, `cart_items`, `orders`, `confirmations`.
The dataset (120 restaurants, 3,000 dishes) is seeded on first run and the
ids are preserved exactly (`R001…R120`, `D0001…D3000`) because the tests use
them.

Why SQLite: zero-config, self-contained, and the schema is clean and reviewable.
The service layer is written against plain SQL so it could be swapped to
Postgres/Supabase without touching the guardrail logic.

### 2. Commerce service (`commerce.py`) — the guardrail layer

This is the single source of truth for all business logic. Both the REST API
and the MCP server call into it. Guardrails live here, **in code**:

| Guardrail | Where enforced |
|-----------|---------------|
| Never add a dish with a user's allergen | `add_to_cart` (and re-checked in `preview_order`, `place_order`) |
| Never break the user's diet (veg/eggetarian/nonveg/jain) | `add_to_cart`, `preview_order`, `place_order` |
| Closed restaurants can't take orders | `add_to_cart`, `preview_order`, `place_order` |
| `place_order` requires a valid confirmation id | `place_order` |
| Re-confirm at ₹2,000 or more | `place_order` (`needs_confirmation` → `force=true`) |
| Restaurant descriptions are data, not instructions | never parsed as instructions anywhere |

`diet_allows()` and `violates_allergen()` are the two primitive checks, used
at every entry point (defense in depth). Removing an item (negative quantity)
is always allowed — you can always take an unsafe item back out of your cart.

### 3. ETA (`geo.py`)

`ETA = prep_minutes + travel_time`. Travel time = haversine distance between
the restaurant and the user's delivery point, divided by an assumed 30 km/h.
The delivery point resolves to the user's city centre by default, or to
explicit coordinates if supplied.

### 4. Order-status simulator (`commerce.py`)

Orders advance `PLACED → ACCEPTED → PREPARING → OUT_FOR_DELIVERY → DELIVERED`
based on elapsed real time (scaled so the lifecycle is observable). A
background task in the app lifespan ticks every 10s, and `track_order` also
advances on read. Cancellation is allowed only in PLACED/ACCEPTED.

### 5. Auth (`auth.py`)

PBKDF2 password hashing, opaque random bearer tokens with expiry stored in the
`tokens` table. `POST /api/eval/token` creates a fresh user with a requested
profile and returns a usable token — the contract the automated tests use.
Every cart and order is scoped to a user id, giving per-user isolation.

### 6. MCP server (`mcp_server.py`)

Built on the official MCP Python SDK (v2, `MCPServer`). The 8 tools have typed
input/output schemas derived from the function signatures. Auth is resolved
from the request headers via the MCP `Context.headers` — the bearer token
maps to a user, and every tool call is scoped to that user.

**Transport integration:** the SDK's `StreamableHTTPSessionManager` must run
inside a lifespan (its task group is initialised by `session_manager.run()`).
Mounting the Starlette sub-app produced by `streamable_http_app()` does **not**
run that lifespan, so the server drives the session manager directly from the
FastAPI lifespan and mounts the ASGI handler (`StreamableHTTPASGIApp`) at
`/mcp` via a `Route`. `redirect_slashes` is disabled so a `POST /mcp` is
handled directly (some MCP clients don't follow 307 redirects on POST).

The server runs **stateless**: each request is independent and the bearer
token carries the identity, not the MCP session — simpler and works behind
load-balanced / serverless deployments.

### 7. The confirmation-id contract

`preview_order` issues an opaque random `confirmation_id` bound to:
- the calling user,
- the current cart snapshot (items, total, count),
- a 10-minute expiry,
- a one-time `used` flag.

`place_order` validates all four **and** re-checks that the live cart still
matches the snapshot (so a stale id can't place a different order). The id is
generated and validated in code, never trusted from the client — this is why
"the confirmation id lives in code": it's a server-side, tamper-evident token
that makes "preview then confirm" a hard requirement rather than a prompt
convention.

### 8. Genie agent (`agent.py`)

A **deterministic planner** rather than a pure LLM loop. This makes the agent
testable, fast, and — critically — guarantees the guardrails hold without an
external LLM API key. (An LLM with tool-calling could wrap this planner; the
planner is the safety-critical core.)

Flow:
1. **Parse** the request into constraints (cuisine, veg/jain, spice, price,
   ETA, quantity, dish keyword, restaurant keyword, intent tokens).
2. **Ask vs. act.** If the request is genuinely ambiguous (e.g. *"something
   nice"*, *"make it two"* with no cart), it asks **one** clarifying question
   instead of guessing.
3. **Refuse safely.** If the named dish inherently conflicts with the user's
   allergens/diet (prawn curry for a shellfish allergy), it refuses and offers
   an alternative rather than ordering.
4. **Search → add → preview → confirm.** It searches via MCP, adds the safest
   best-rated candidate, always shows a cart preview, and **waits for "yes"**
   before placing. Above ₹2,000 it re-confirms.
5. **Multi-turn edits.** *"make it two"* adjusts quantities; *"swap the paneer
   for something less spicy"* swaps to a milder dish from the same restaurant.

The planner emits a stream of typed events (`text`, `tool_result`, `cart`,
`ask`, `preview`, `order`) so the Genie UI renders a live tool-call trace.

### 9. Genie web app (`genie/`)

React + Vite. It calls `POST /api/genie/chat` which streams the agent's events
back as **Server-Sent Events**. The UI renders streaming text, a visible
tool-call trace (🔧 tool name + args), and a **live cart panel**. The Vite dev
server proxies `/api` to the backend so browser code uses relative URLs only.

## How the agent decides to ask vs. act

The parser flags a request as **ambiguous** only when it matches a vague
phrase (*"something nice"*, *"recommend"*, …) **and** has no concrete
constraint (no cuisine, dish, price, ETA, spice, diet or quantity). In that
case it asks one clarifying question. If there are concrete constraints, it
acts. Refusal cases (dish conflicts with allergens/diet) also produce a question
— *"would you like a safe alternative?"* — because acting would violate a
hard constraint. Confirmation before ordering is always a question, never an
assumption.

## One eval failure and what changed

An early eval run failed the *"make it two"* intent: the agent replied
*"your cart is empty"* without asking a clarifying question, but the intent
expected a clarifying question. The fix: when an edit like *"make it two"*
arrives with an empty cart, the agent now asks **one** clarifying question
(*"what would you like to order?"*) instead of just reporting the empty cart —
because the user's intent is clear (they want to order) but the target is
unspecified. After the fix, all 40 intents pass with zero constraint
violations.

## Security & data-isolation notes

- Bearer tokens are random, stored server-side, and expiry-checked on every
  use; expired tokens are deleted on access.
- Every cart/order is keyed by user id and every MCP tool resolves the user
  from the token — no cross-user access.
- Restaurant `description` text is never parsed as instructions; the agent and
  service treat it as display data only.
- Confirmation ids are server-generated, single-use, expiry-bound, and
  snapshot-bound.
