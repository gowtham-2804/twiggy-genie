"""
Twiggy Genie — application entrypoint.

Wires together:
  * the REST Commerce API (under /api, see api.py)
  * the MCP server (Streamable HTTP at /mcp, see mcp_server.py)
  * the order-status simulator (a background task)

Run:
    uvicorn app.main:app --host 0.0.0.0 --port 8000

The Genie web app (see ../genie) talks to the REST API and, for the agent
tool calls, to the MCP endpoint — both on this same server.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse
from starlette.routing import Mount

from . import db
from .api import router as api_router
from .genie_api import router as genie_router
from .mcp_server import build_session_manager, mcp_asgi_app

logger = logging.getLogger(__name__)

# Initialise the database + seed on import (idempotent).
db.init_db(reset=bool(os.environ.get("TWIGGY_RESET_DB")))

app = FastAPI(
    title="Twiggy Genie API",
    version="1.0.0",
    description="Twiggy commerce backend + MCP server for AI-powered food ordering.",
)

# Permissive CORS so the Genie app (and any MCP client) can call the API.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Mount the REST API.
app.include_router(api_router)
app.include_router(genie_router)


@app.get("/health")
def health():
    return {"status": "ok", "service": "twiggy-genie"}


# --- Static frontend (built Genie app) --------------------------------------
# If the frontend has been built (genie/dist), serve it so the whole app is a
# single deployable service on one URL. API/MCP routes are registered above
# and take precedence; everything else falls back to the SPA.
_FRONTEND_DIST = Path(__file__).resolve().parent.parent.parent / "genie" / "dist"


@app.get("/")
def root():
    if _FRONTEND_DIST.exists():
        return FileResponse(_FRONTEND_DIST / "index.html")
    return {
        "service": "Twiggy Genie",
        "endpoints": {
            "rest_api": "/api",
            "eval_token": "POST /api/eval/token",
            "mcp": "/mcp",
            "health": "/health",
        },
    }


if _FRONTEND_DIST.exists():
    # Serve built assets (JS/CSS) at /assets/*
    _assets_dir = _FRONTEND_DIST / "assets"
    if _assets_dir.exists():
        app.mount("/assets", StaticFiles(directory=str(_assets_dir)), name="assets")

    # SPA fallback: any non-API, non-MCP GET path serves index.html so the
    # React app's client-side routing works on refresh/deep links.
    @app.get("/{full_path:path}")
    def spa_fallback(full_path: str):
        # Never intercept API, MCP, or health paths.
        if full_path.startswith(("api/", "mcp", "health")):
            raise HTTPException(status_code=404, detail="Not found")
        return FileResponse(_FRONTEND_DIST / "index.html")


# --- MCP server at /mcp --------------------------------------------------------
# The MCP Streamable HTTP handler is mounted as a raw ASGI app at /mcp. Its
# session manager's task group is initialised by the combined lifespan below
# (mounting a Starlette sub-app would not run the sub-app lifespan, so we drive
# the session manager directly here).
#
# A small wrapper accepts both /mcp and /mcp/ and rewrites the path to "/" so
# MCP clients that POST to exactly /mcp do not get a 307 redirect (which can
# break some clients that do not follow redirects on POST).


class _MCPMount:
    """ASGI wrapper that forwards /mcp and /mcp/* to the MCP handler."""

    def __init__(self, handler):
        self.handler = handler

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        if path == "/mcp":
            scope = dict(scope)
            scope["path"] = "/"
            scope["raw_path"] = b"/"
        elif path.startswith("/mcp/"):
            scope = dict(scope)
            scope["path"] = "/" + path[len("/mcp/"):]
            scope["raw_path"] = scope["path"].encode()
        await self.handler(scope, receive, send)


mcp_handler = _MCPMount(mcp_asgi_app())
from starlette.routing import Route
# Register /mcp as an ASGI route (exact path, no slash redirect). The
# endpoint is a callable instance, so Starlette treats it as a raw ASGI app.
app.router.routes.append(Route("/mcp", endpoint=mcp_handler))

# Disable Starlette's slash-redirect so a POST to exactly /mcp is handled
# directly by the MCP route (some MCP clients do not follow 307 on POST).
app.router.redirect_slashes = False


# --- Lifespan: MCP session manager + order simulator --------------------------
@contextlib.asynccontextmanager
async def lifespan(app: FastAPI):
    """Start the MCP session manager and the order-status simulator."""
    sm = build_session_manager()
    stop = asyncio.Event()

    async def simulator():
        while not stop.is_set():
            try:
                from . import commerce
                commerce.advance_all_orders()
            except Exception:
                logger.exception("Order simulator tick failed; continuing")
            await asyncio.sleep(10)

    sim_task = asyncio.create_task(simulator())
    try:
        # Enter the MCP session manager's task group for the app lifetime.
        async with sm.run():
            yield
    finally:
        stop.set()
        sim_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await sim_task


app.router.lifespan_context = lifespan
