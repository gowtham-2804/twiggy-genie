"""
Genie web-app API — streaming chat endpoint.

Exposes the Genie agent to the Genie web UI as a Server-Sent Events stream,
so the UI can render streaming replies, a live tool-call trace and a live cart
panel. The agent runs server-side and calls the MCP tools over Streamable HTTP
exactly like an external MCP client.

Endpoints:
  POST /api/genie/session  — create or log in a user; returns token + profile
  POST /api/genie/chat     — stream agent events (SSE) for a message
  GET  /api/genie/cart     — current cart (for the live cart panel)
"""
from __future__ import annotations

import json
import secrets
from typing import Any

from fastapi import APIRouter, Header, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from . import auth, commerce
from .agent import GenieAgent, MCPClient

router = APIRouter(prefix="/api/genie")


def _bearer(header: str) -> str:
    if not header:
        return ""
    parts = header.split(None, 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1].strip()
    return header.strip()


class SessionBody(BaseModel):
    email: str | None = None
    name: str = "Genie User"
    password: str = "password"
    diet: str = "veg"
    allergens: list[str] = []
    city: str = "Bengaluru"
    address: str = ""
    default_budget: int = 2000


class ChatBody(BaseModel):
    message: str


@router.post("/session")
def session(body: SessionBody):
    """Create or log in a user and return a token + profile for the web app."""
    if body.email:
        try:
            user = auth.authenticate(body.email, body.password)
        except ValueError:
            user = auth.register_user(
                email=body.email, name=body.name, password=body.password,
                diet=body.diet, allergens=body.allergens, city=body.city,
                address=body.address, default_budget=body.default_budget)
    else:
        user = auth.register_user(
            email=f"genie_{secrets.token_hex(4)}@twiggy.test",
            name=body.name, password=body.password, diet=body.diet,
            allergens=body.allergens, city=body.city, address=body.address,
            default_budget=body.default_budget)
    token = auth.issue_token(user["id"])
    return {"token": token, "user": user}


@router.get("/cart")
def cart(authorization: str = Header(default="")):
    token = _bearer(authorization)
    user = auth.get_user_by_token(token) if token else None
    if not user:
        raise HTTPException(status_code=401, detail="Invalid or missing bearer token")
    return commerce.view_cart(user["id"])


@router.post("/chat")
def chat(body: ChatBody, authorization: str = Header(default="")):
    """Stream Genie agent events for a message as Server-Sent Events."""
    token = _bearer(authorization)
    user = auth.get_user_by_token(token) if token else None
    if not user:
        raise HTTPException(status_code=401, detail="Invalid or missing bearer token")

    client = MCPClient("http://localhost:8000/mcp", token)
    agent = GenieAgent(client, user)

    def event_stream():
        try:
            for ev in agent.run(body.message):
                payload = json.dumps({"type": ev.type, "data": ev.data},
                                     ensure_ascii=False)
                yield f"data: {payload}\n\n"
        except Exception as e:  # pragma: no cover - surface errors to the UI
            payload = json.dumps({"type": "error", "data": {"error": str(e)}})
            yield f"data: {payload}\n\n"
        yield "data: [done]\n\n"

    return StreamingResponse(event_stream(), media_type="text/event-stream")
