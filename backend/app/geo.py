"""
Geo and ETA helpers.

Delivery ETA = prep_minutes + travel time.
Travel time is derived from the haversine distance between the restaurant and
the user's delivery point, divided by an assumed average delivery speed.

Because the dataset gives restaurant coordinates but user addresses are free
text, we resolve the user's delivery point to a city-centre coordinate by
default. A user (or the agent) may supply an explicit lat/lng to refine it.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

# Assumed average delivery speed in km/min (≈ 30 km/h city traffic).
KM_PER_MIN = 0.5

# City-centre coordinates (approx) used to resolve a delivery address to a
# point when the address has no explicit coordinates.
CITY_COORDS = {
    "Bengaluru": (12.9716, 77.5946),
    "Mumbai": (19.0760, 72.8777),
    "Delhi": (28.6139, 77.2090),
    "Hyderabad": (17.3850, 78.4867),
    "Chennai": (13.0827, 80.2707),
    "Pune": (18.5204, 73.8567),
}


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Great-circle distance in kilometres between two lat/lng points."""
    r = 6371.0
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlmb = math.radians(lng2 - lng1)
    a = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlmb / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def resolve_user_coords(
    city: str, lat: float | None = None, lng: float | None = None
) -> tuple[float, float]:
    """Resolve a delivery point to coordinates.

    Prefers explicit coordinates; falls back to the city centre for the user's
    city so travel time is always well-defined.
    """
    if lat is not None and lng is not None:
        return lat, lng
    centre = CITY_COORDS.get(city, CITY_COORDS["Bengaluru"])
    return centre


@dataclass
class EtaBreakdown:
    prep_minutes: int
    distance_km: float
    travel_minutes: float
    eta_minutes: int


def compute_eta(
    prep_minutes: int,
    rest_lat: float,
    rest_lng: float,
    user_city: str,
    user_lat: float | None = None,
    user_lng: float | None = None,
) -> EtaBreakdown:
    """Compute delivery ETA breakdown for a dish at a restaurant to a user."""
    ulat, ulng = resolve_user_coords(user_city, user_lat, user_lng)
    dist = haversine_km(rest_lat, rest_lng, ulat, ulng)
    travel = dist / KM_PER_MIN
    eta = int(round(prep_minutes + travel))
    return EtaBreakdown(
        prep_minutes=prep_minutes,
        distance_km=round(dist, 2),
        travel_minutes=round(travel, 1),
        eta_minutes=eta,
    )


def eta_for_dish(
    dish: dict,
    restaurant: dict,
    user_city: str,
    user_lat: float | None = None,
    user_lng: float | None = None,
) -> int:
    """Convenience wrapper returning just the integer ETA minutes."""
    return compute_eta(
        dish["prep_minutes"],
        restaurant["lat"],
        restaurant["lng"],
        user_city,
        user_lat,
        user_lng,
    ).eta_minutes
