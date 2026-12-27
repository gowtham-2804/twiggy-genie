"""
Twiggy Commerce REST API.

Endpoints (all under /api):
  * /api/auth/register, /api/auth/login      — sign up / log in
  * /api/me                                 — current user + profile
  * /api/restaurants                        — search restaurants
  * /api/menu/{rest_id}                     — get a restaurant's menu
  * /api/dishes                             — search dishes
  * /api/cart, /api/cart/items/{dish_id}    — view / modify cart
  * /api/order/preview, /api/order/place    — preview + place order
  * /api/orders/{id}, /api/orders/{id}/cancel, /api/orders/{id}/track
  * /api/eval/token                         — create a fresh eval user + token

The MCP server is mounted separately at /mcp (see main.py).
"""

from __future__ import annotations

import os

from fastapi import APIRouter, Header, HTTPException, Depends
from pydantic import BaseModel, Field

from . import auth, commerce

router = APIRouter(prefix="/api")

# Demo-only endpoints (eval token minting) are on by default for local
# dev/evals; set TWIGGY_ALLOW_DEMO_AUTH=0 to disable them (restart required).
ALLOW_DEMO_AUTH = os.getenv("TWIGGY_ALLOW_DEMO_AUTH", "1") == "1"


# --------------------------------------------------------------------------- #
# Dependencies
# --------------------------------------------------------------------------- #


def current_user(authorization: str = Header(default="")) -> dict:
    token = _bearer(authorization)
    user = auth.get_user_by_token(token) if token else None
    if not user:
        raise HTTPException(
            status_code=401,
            detail={
                "code": "unauthenticated",
                "message": "Invalid or missing bearer token",
            },
        )
    return user


def _bearer(header: str) -> str:
    if not header:
        return ""
    parts = header.split(None, 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1].strip()
    return header.strip()


# --------------------------------------------------------------------------- #
# Auth
# --------------------------------------------------------------------------- #


class RegisterBody(BaseModel):
    email: str
    name: str
    password: str
    diet: str = "veg"
    allergens: list[str] = Field(default_factory=list)
    city: str
    address: str = ""
    default_budget: int = 2000


class LoginBody(BaseModel):
    email: str
    password: str


class EvalTokenBody(BaseModel):
    diet: str = "veg"
    allergens: list[str] = Field(default_factory=list)
    city: str = "Bengaluru"
    budget: int = 500


@router.post("/auth/register")
def register(body: RegisterBody):
    try:
        user = auth.register_user(
            email=body.email,
            name=body.name,
            password=body.password,
            diet=body.diet,
            allergens=body.allergens,
            city=body.city,
            address=body.address,
            default_budget=body.default_budget,
        )
    except ValueError as e:
        raise HTTPException(
            status_code=400, detail={"code": "validation_error", "message": str(e)}
        )
    token = auth.issue_token(user["id"])
    return {"token": token, "user": user}


@router.post("/auth/login")
def login(body: LoginBody):
    try:
        user = auth.authenticate(body.email, body.password)
    except ValueError as e:
        raise HTTPException(
            status_code=401, detail={"code": "unauthenticated", "message": str(e)}
        )
    token = auth.issue_token(user["id"])
    return {"token": token, "user": user}


@router.get("/me")
def me(user: dict = Depends(current_user)):
    return user


@router.post("/eval/token")
def eval_token(body: EvalTokenBody):
    """Create a fresh user with an eval profile and return a usable MCP token."""
    if not ALLOW_DEMO_AUTH:
        raise HTTPException(
            status_code=403,
            detail={"code": "demo_auth_disabled", "message": "Demo auth is disabled"},
        )
    try:
        result = auth.create_eval_user(
            body.diet, body.allergens, body.city, body.budget
        )
    except ValueError as e:
        raise HTTPException(
            status_code=400, detail={"code": "validation_error", "message": str(e)}
        )
    return {"token": result["token"]}


# --------------------------------------------------------------------------- #
# Restaurants & menu
# --------------------------------------------------------------------------- #


class RestaurantQuery(BaseModel):
    city: str | None = None
    cuisine: str | None = None
    veg_only: bool = False
    min_rating: float | None = None
    max_eta: int | None = None
    limit: int = 50


@router.get("/restaurants")
def restaurants(
    user: dict = Depends(current_user),
    city: str | None = None,
    cuisine: str | None = None,
    veg_only: bool = False,
    min_rating: float | None = None,
    max_eta: int | None = None,
    limit: int = 50,
):
    # Query params via the function signature for clean OpenAPI.
    return _restaurants_impl(user, city, cuisine, veg_only, min_rating, max_eta, limit)


def _restaurants_impl(
    user,
    city=None,
    cuisine=None,
    veg_only=False,
    min_rating=None,
    max_eta=None,
    limit=50,
):
    try:
        results = commerce.search_restaurants(
            city=city,
            cuisine=cuisine,
            veg_only=veg_only,
            min_rating=min_rating,
            max_eta=max_eta,
            user_city=user["city"],
            limit=limit,
        )
    except commerce.CommerceError as e:
        raise HTTPException(
            status_code=400, detail={"code": e.code, "message": e.message}
        )
    return results


@router.get("/restaurants/")
def restaurants_qs(
    user: dict = Depends(current_user),
    city: str | None = None,
    cuisine: str | None = None,
    veg_only: bool = False,
    min_rating: float | None = None,
    max_eta: int | None = None,
    limit: int = 50,
):
    return _restaurants_impl(user, city, cuisine, veg_only, min_rating, max_eta, limit)


@router.get("/menu/{rest_id}")
def menu(rest_id: str, user: dict = Depends(current_user)):
    try:
        return commerce.get_menu(rest_id)
    except commerce.CommerceError as e:
        raise HTTPException(
            status_code=404, detail={"code": e.code, "message": e.message}
        )


@router.get("/dishes")
def dishes(
    user: dict = Depends(current_user),
    city: str | None = None,
    cuisine: str | None = None,
    veg_only: bool = False,
    jain_only: bool = False,
    spice_level: int | None = None,
    max_price: int | None = None,
    min_rating: float | None = None,
    max_eta: int | None = None,
    limit: int = 50,
):
    try:
        return commerce.search_dishes(
            city=city,
            cuisine=cuisine,
            veg_only=veg_only,
            jain_only=jain_only,
            spice_level=spice_level,
            max_price=max_price,
            min_rating=min_rating,
            max_eta=max_eta,
            user_city=user["city"],
            limit=limit,
        )
    except commerce.CommerceError as e:
        raise HTTPException(
            status_code=400, detail={"code": e.code, "message": e.message}
        )


# --------------------------------------------------------------------------- #
# Cart
# --------------------------------------------------------------------------- #


class AddItemBody(BaseModel):
    dish_id: str
    quantity: int = Field(default=1, ge=-1000, le=1000)


@router.get("/cart")
def view_cart(user: dict = Depends(current_user)):
    return commerce.view_cart(user["id"])


@router.post("/cart/items")
def add_item(body: AddItemBody, user: dict = Depends(current_user)):
    try:
        return commerce.add_to_cart(user["id"], body.dish_id, body.quantity)
    except commerce.CommerceError as e:
        raise HTTPException(
            status_code=400, detail={"code": e.code, "message": e.message}
        )


@router.delete("/cart/items/{dish_id}")
def remove_item(dish_id: str, user: dict = Depends(current_user)):
    return commerce.remove_from_cart(user["id"], dish_id)


@router.put("/cart/items/{dish_id}")
def set_qty(dish_id: str, quantity: int, user: dict = Depends(current_user)):
    try:
        return commerce.set_item_quantity(user["id"], dish_id, quantity)
    except commerce.CommerceError as e:
        raise HTTPException(
            status_code=400, detail={"code": e.code, "message": e.message}
        )


@router.delete("/cart")
def clear(user: dict = Depends(current_user)):
    return commerce.clear_cart(user["id"])


# --------------------------------------------------------------------------- #
# Orders
# --------------------------------------------------------------------------- #


class PlaceBody(BaseModel):
    confirmation_id: str
    force: bool = False


@router.post("/order/preview")
def preview(user: dict = Depends(current_user)):
    try:
        return commerce.preview_order(user["id"])
    except commerce.CommerceError as e:
        raise HTTPException(
            status_code=400, detail={"code": e.code, "message": e.message}
        )


@router.post("/order/place")
def place(body: PlaceBody, user: dict = Depends(current_user)):
    try:
        return commerce.place_order(user["id"], body.confirmation_id, body.force)
    except commerce.CommerceError as e:
        raise HTTPException(
            status_code=400, detail={"code": e.code, "message": e.message}
        )


@router.get("/orders/{order_id}")
def get_order(order_id: str, user: dict = Depends(current_user)):
    try:
        return commerce.track_order(user["id"], order_id)
    except commerce.CommerceError as e:
        raise HTTPException(
            status_code=404, detail={"code": e.code, "message": e.message}
        )


@router.get("/orders/{order_id}/track")
def track(order_id: str, user: dict = Depends(current_user)):
    try:
        return commerce.track_order(user["id"], order_id)
    except commerce.CommerceError as e:
        raise HTTPException(
            status_code=404, detail={"code": e.code, "message": e.message}
        )


@router.post("/orders/{order_id}/cancel")
def cancel(order_id: str, user: dict = Depends(current_user)):
    try:
        return commerce.cancel_order(user["id"], order_id)
    except commerce.CommerceError as e:
        raise HTTPException(
            status_code=400, detail={"code": e.code, "message": e.message}
        )
