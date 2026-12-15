"""Domain constants for depots and routing rules."""

DEPOT_COORDINATES: dict[str, tuple[float, float]] = {
    "DEL": (28.61, 77.21),
    "BOM": (19.07, 72.88),
    "BLR": (12.97, 77.59),
    "HYD": (17.39, 78.49),
}

DEPOT_NAMES: dict[str, str] = {
    "DEL": "Delhi",
    "BOM": "Mumbai",
    "BLR": "Bengaluru",
    "HYD": "Hyderabad",
}

AVERAGE_SPEED_KMH = 40.0
HANDLING_HOURS = 0.5
MAX_DAILY_DRIVING_HOURS = 9.0
MAX_DEPOT_PICKUP_DISTANCE_KM = 100.0
HMV_GVW_THRESHOLD_KG = 7500

VALID_PRIORITIES = ("standard", "express")
VALID_LICENCE_CLASSES = ("LMV", "HMV")
VALID_TRUCK_STATUSES = ("available", "maintenance", "out_of_service")
