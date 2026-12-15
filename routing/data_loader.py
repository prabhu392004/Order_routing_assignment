"""CSV loading and defensive validation for untrusted input data."""

from __future__ import annotations

import csv
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from django.conf import settings
from django.db import transaction

from routing.constants import (
    DEPOT_COORDINATES,
    MAX_DAILY_DRIVING_HOURS,
    VALID_LICENCE_CLASSES,
    VALID_PRIORITIES,
    VALID_TRUCK_STATUSES,
)
from routing.models import Assignment, Driver, Truck

logger = logging.getLogger(__name__)


@dataclass
class DataLoadReport:
    """Summary of CSV ingestion including any rejected/quarantined rows."""

    drivers_loaded: int = 0
    trucks_loaded: int = 0
    rejected_drivers: list[dict[str, Any]] = field(default_factory=list)
    rejected_trucks: list[dict[str, Any]] = field(default_factory=list)


def _parse_bool(raw: Any, field_name: str) -> bool:
    val = str(raw).strip().lower()
    if val in ("true", "1", "yes"):
        return True
    if val in ("false", "0", "no"):
        return False
    raise ValueError(f"Invalid boolean for '{field_name}': {raw!r}")


def _parse_float(raw: Any, field_name: str) -> float:
    try:
        val = float(str(raw).strip())
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid number for '{field_name}': {raw!r}") from exc
    if val != val or val in (float("inf"), float("-inf")):
        raise ValueError(f"Non-finite number for '{field_name}': {raw!r}")
    return val


def validate_driver_row(row: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize one driver CSV row."""
    driver_id = str(row.get("driver_id", "")).strip()
    name = str(row.get("name", "")).strip()
    licence_class = str(row.get("licence_class", "")).strip().upper()
    depot = str(row.get("depot", "")).strip().upper()

    if not driver_id:
        raise ValueError("Missing driver_id")
    if not name:
        raise ValueError("Missing driver name")
    if licence_class not in VALID_LICENCE_CLASSES:
        raise ValueError(f"Unknown licence_class: {licence_class!r}")
    if depot not in DEPOT_COORDINATES:
        raise ValueError(f"Unknown depot: {depot!r}")

    hazmat_certified = _parse_bool(row.get("hazmat_certified"), "hazmat_certified")
    on_duty = _parse_bool(row.get("on_duty"), "on_duty")
    hours_driven = _parse_float(row.get("hours_driven_today"), "hours_driven_today")
    rating = _parse_float(row.get("rating"), "rating")

    if hours_driven < 0 or hours_driven > 24:
        raise ValueError(
            f"hours_driven_today out of range [0, 24]: {hours_driven}"
        )
    if hours_driven > MAX_DAILY_DRIVING_HOURS:
        logger.warning(
            "Driver %s already exceeds %sh daily limit (%sh)",
            driver_id,
            MAX_DAILY_DRIVING_HOURS,
            hours_driven,
        )
    if rating < 0 or rating > 5:
        raise ValueError(f"rating out of range [0, 5]: {rating}")

    return {
        "driver_id": driver_id,
        "name": name,
        "licence_class": licence_class,
        "hazmat_certified": hazmat_certified,
        "depot": depot,
        "hours_driven_today": hours_driven,
        "on_duty": on_duty,
        "rating": rating,
    }


def validate_truck_row(row: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize one truck CSV row."""
    truck_id = str(row.get("truck_id", "")).strip()
    truck_type = str(row.get("type", "")).strip()
    depot = str(row.get("depot", "")).strip().upper()
    status = str(row.get("status", "")).strip().lower()

    if not truck_id:
        raise ValueError("Missing truck_id")
    if not truck_type:
        raise ValueError("Missing truck type")
    if depot not in DEPOT_COORDINATES:
        raise ValueError(f"Unknown depot: {depot!r}")
    if status not in VALID_TRUCK_STATUSES:
        raise ValueError(f"Unknown truck status: {status!r}")

    capacity_kg = _parse_float(row.get("capacity_kg"), "capacity_kg")
    capacity_m3 = _parse_float(row.get("capacity_m3"), "capacity_m3")
    gvw_kg = _parse_float(row.get("gvw_kg"), "gvw_kg")
    refrigerated = _parse_bool(row.get("refrigerated"), "refrigerated")
    hazmat_approved = _parse_bool(row.get("hazmat_approved"), "hazmat_approved")

    if capacity_kg <= 0 or capacity_m3 <= 0 or gvw_kg <= 0:
        raise ValueError("Capacity and GVW values must be > 0")

    return {
        "truck_id": truck_id,
        "truck_type": truck_type,
        "capacity_kg": capacity_kg,
        "capacity_m3": capacity_m3,
        "gvw_kg": gvw_kg,
        "refrigerated": refrigerated,
        "hazmat_approved": hazmat_approved,
        "depot": depot,
        "status": status,
    }


def load_orders_csv_safely(
    csv_path: Path,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """
    Parse orders.csv defensively, quarantining duplicates and malformed rows.

    Returns (valid_orders, rejected_rows).
    """
    valid_orders: list[dict[str, Any]] = []
    rejected_rows: list[dict[str, Any]] = []
    seen_order_ids: set[str] = set()

    with csv_path.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        for line_num, row in enumerate(reader, start=2):
            try:
                order_id = str(row.get("order_id", "")).strip()
                if not order_id:
                    raise ValueError("Missing order_id")
                if order_id in seen_order_ids:
                    raise ValueError(f"Duplicate order_id '{order_id}' in CSV")

                pickup_lat = _parse_float(row.get("pickup_lat"), "pickup_lat")
                pickup_lon = _parse_float(row.get("pickup_lon"), "pickup_lon")
                drop_lat = _parse_float(row.get("drop_lat"), "drop_lat")
                drop_lon = _parse_float(row.get("drop_lon"), "drop_lon")
                if not (-90 <= pickup_lat <= 90 and -90 <= drop_lat <= 90):
                    raise ValueError("Latitude out of [-90, 90]")
                if not (-180 <= pickup_lon <= 180 and -180 <= drop_lon <= 180):
                    raise ValueError("Longitude out of [-180, 180]")

                weight_kg = _parse_float(row.get("weight_kg"), "weight_kg")
                volume_m3 = _parse_float(row.get("volume_m3"), "volume_m3")
                if weight_kg <= 0 or volume_m3 <= 0:
                    raise ValueError(
                        f"weight_kg ({weight_kg}) and volume_m3 ({volume_m3}) must be > 0"
                    )

                priority = str(row.get("priority", "")).strip().lower()
                if priority not in VALID_PRIORITIES:
                    raise ValueError(f"Unknown priority: {priority!r}")

                temp_controlled = _parse_bool(
                    row.get("temp_controlled"), "temp_controlled"
                )
                hazmat = _parse_bool(row.get("hazmat"), "hazmat")
                customer = str(row.get("customer", "")).strip()

                seen_order_ids.add(order_id)
                valid_orders.append(
                    {
                        "order_id": order_id,
                        "customer": customer,
                        "pickup_lat": pickup_lat,
                        "pickup_lon": pickup_lon,
                        "drop_lat": drop_lat,
                        "drop_lon": drop_lon,
                        "weight_kg": weight_kg,
                        "volume_m3": volume_m3,
                        "temp_controlled": temp_controlled,
                        "hazmat": hazmat,
                        "priority": priority,
                    }
                )
            except ValueError as exc:
                rejected_rows.append(
                    {"line": line_num, "row": dict(row), "reason": str(exc)}
                )

    return valid_orders, rejected_rows


@transaction.atomic
def load_fleet_from_csv(
    data_dir: Path | None = None, reset: bool = False
) -> DataLoadReport:
    """Load drivers.csv and trucks.csv into the database safely."""
    directory = Path(data_dir or settings.DATA_DIR)
    drivers_path = directory / "drivers.csv"
    trucks_path = directory / "trucks.csv"

    report = DataLoadReport()

    if reset:
        Assignment.objects.all().delete()
        Driver.objects.all().delete()
        Truck.objects.all().delete()

    seen_driver_ids: set[str] = set()
    if drivers_path.exists():
        with drivers_path.open("r", encoding="utf-8", newline="") as handle:
            for line_num, row in enumerate(csv.DictReader(handle), start=2):
                try:
                    cleaned = validate_driver_row(row)
                    if cleaned["driver_id"] in seen_driver_ids:
                        raise ValueError(
                            f"Duplicate driver_id: {cleaned['driver_id']}"
                        )
                    seen_driver_ids.add(cleaned["driver_id"])
                    Driver.objects.update_or_create(
                        driver_id=cleaned["driver_id"],
                        defaults={
                            k: v for k, v in cleaned.items() if k != "driver_id"
                        },
                    )
                    report.drivers_loaded += 1
                except ValueError as exc:
                    report.rejected_drivers.append(
                        {"line": line_num, "row": dict(row), "reason": str(exc)}
                    )

    seen_truck_ids: set[str] = set()
    if trucks_path.exists():
        with trucks_path.open("r", encoding="utf-8", newline="") as handle:
            for line_num, row in enumerate(csv.DictReader(handle), start=2):
                try:
                    cleaned = validate_truck_row(row)
                    if cleaned["truck_id"] in seen_truck_ids:
                        raise ValueError(
                            f"Duplicate truck_id: {cleaned['truck_id']}"
                        )
                    seen_truck_ids.add(cleaned["truck_id"])
                    Truck.objects.update_or_create(
                        truck_id=cleaned["truck_id"],
                        defaults={
                            k: v for k, v in cleaned.items() if k != "truck_id"
                        },
                    )
                    report.trucks_loaded += 1
                except ValueError as exc:
                    report.rejected_trucks.append(
                        {"line": line_num, "row": dict(row), "reason": str(exc)}
                    )

    return report


def ensure_seed_data_loaded() -> None:
    """Auto-seed fleet tables once if both tables are empty."""
    if not getattr(settings, "AUTO_SEED_ON_STARTUP", False):
        return
    if Driver.objects.exists() or Truck.objects.exists():
        return
    load_fleet_from_csv()
