"""Geographic distance and trip estimation helpers."""

import math

from routing.constants import (
    AVERAGE_SPEED_KMH,
    DEPOT_COORDINATES,
    HANDLING_HOURS,
)

EARTH_RADIUS_KM = 6371.0088


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Compute great-circle distance in kilometers between two WGS84 coordinates."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lambda = math.radians(lon2 - lon1)

    a = (
        math.sin(d_phi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2.0) ** 2
    )
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))
    return EARTH_RADIUS_KM * c


def estimate_trip(
    depot_code: str,
    pickup_lat: float,
    pickup_lon: float,
    drop_lat: float,
    drop_lon: float,
) -> tuple[float, float, float, float]:
    """
    Calculate distances and estimated trip hours from a depot.

    Returns (depot_to_pickup_km, pickup_to_drop_km, total_distance_km, estimated_hours).
    """
    depot_lat, depot_lon = DEPOT_COORDINATES[depot_code]
    depot_to_pickup_km = haversine_km(depot_lat, depot_lon, pickup_lat, pickup_lon)
    pickup_to_drop_km = haversine_km(pickup_lat, pickup_lon, drop_lat, drop_lon)
    total_distance_km = depot_to_pickup_km + pickup_to_drop_km
    estimated_hours = (total_distance_km / AVERAGE_SPEED_KMH) + HANDLING_HOURS
    return depot_to_pickup_km, pickup_to_drop_km, total_distance_km, estimated_hours
