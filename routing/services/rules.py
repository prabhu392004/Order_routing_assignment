"""Hard routing rule evaluation and structured rejection diagnostics."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from routing.constants import (
    DEPOT_COORDINATES,
    HMV_GVW_THRESHOLD_KG,
    MAX_DAILY_DRIVING_HOURS,
    MAX_DEPOT_PICKUP_DISTANCE_KM,
)
from routing.models import Driver, Truck
from routing.services.geo import estimate_trip, haversine_km


@dataclass(frozen=True)
class CandidatePair:
    """A valid (driver, truck) pair along with computed trip metrics."""

    depot: str
    driver: Driver
    truck: Truck
    depot_to_pickup_km: float
    pickup_to_drop_km: float
    total_distance_km: float
    estimated_hours: float


def _check_truck_for_order(
    truck: Truck, order: dict[str, Any]
) -> list[tuple[str, str]]:
    """Return list of (rule_code, message) failures for a truck."""
    failures: list[tuple[str, str]] = []
    if truck.status != "available" or truck.is_assigned:
        reason = (
            f"status={truck.status}"
            if truck.status != "available"
            else "already assigned to an open order"
        )
        failures.append(
            ("RULE_1_AVAILABILITY", f"Truck {truck.truck_id} unavailable ({reason})")
        )
    if (
        truck.capacity_kg < order["weight_kg"]
        or truck.capacity_m3 < order["volume_m3"]
    ):
        failures.append(
            (
                "RULE_2_CAPACITY",
                f"Truck {truck.truck_id} capacity ({truck.capacity_kg} kg, "
                f"{truck.capacity_m3} m3) < order ({order['weight_kg']} kg, "
                f"{order['volume_m3']} m3)",
            )
        )
    if order["temp_controlled"] and not truck.refrigerated:
        failures.append(
            (
                "RULE_3_REFRIGERATION",
                f"Truck {truck.truck_id} is not refrigerated",
            )
        )
    if order["hazmat"] and not truck.hazmat_approved:
        failures.append(
            (
                "RULE_4_HAZMAT",
                f"Truck {truck.truck_id} is not hazmat-approved",
            )
        )
    return failures


def _check_driver_for_order(
    driver: Driver, order: dict[str, Any], estimated_hours: float
) -> list[tuple[str, str]]:
    """Return list of (rule_code, message) failures for a driver."""
    failures: list[tuple[str, str]] = []
    if not driver.on_duty or driver.is_assigned:
        reason = (
            "off duty"
            if not driver.on_duty
            else "already assigned to an open order"
        )
        failures.append(
            (
                "RULE_1_AVAILABILITY",
                f"Driver {driver.driver_id} unavailable ({reason})",
            )
        )
    if order["hazmat"] and not driver.hazmat_certified:
        failures.append(
            (
                "RULE_4_HAZMAT",
                f"Driver {driver.driver_id} is not hazmat-certified",
            )
        )
    projected_hours = driver.hours_driven_today + estimated_hours
    if projected_hours > MAX_DAILY_DRIVING_HOURS + 1e-9:
        failures.append(
            (
                "RULE_7_DRIVER_HOURS",
                f"Driver {driver.driver_id} projected hours "
                f"{projected_hours:.2f}h ({driver.hours_driven_today:.2f}h + "
                f"{estimated_hours:.2f}h) exceed {MAX_DAILY_DRIVING_HOURS}h limit",
            )
        )
    return failures


def evaluate_order_candidates(
    order: dict[str, Any],
    drivers: list[Driver],
    trucks: list[Truck],
) -> tuple[list[CandidatePair], list[dict[str, Any]]]:
    """
    Evaluate all 8 hard rules across depots.

    Returns (valid_candidates, blocked_by). When valid_candidates is non-empty,
    blocked_by is empty. When valid_candidates is empty, blocked_by contains
    actionable, rule-level reasons explaining why routing failed.
    """
    depot_distances: list[tuple[str, float]] = []
    for depot_code, (d_lat, d_lon) in DEPOT_COORDINATES.items():
        dist = haversine_km(d_lat, d_lon, order["pickup_lat"], order["pickup_lon"])
        depot_distances.append((depot_code, dist))
    depot_distances.sort(key=lambda item: item[1])

    eligible_depots = [
        (code, dist)
        for code, dist in depot_distances
        if dist <= MAX_DEPOT_PICKUP_DISTANCE_KM + 1e-9
    ]

    if not eligible_depots:
        nearest_depot, nearest_km = depot_distances[0]
        return [], [
            {
                "rule": "RULE_8_PICKUP_DISTANCE",
                "message": (
                    f"Pickup ({order['pickup_lat']}, {order['pickup_lon']}) is not "
                    f"within {MAX_DEPOT_PICKUP_DISTANCE_KM:.0f} km of any depot. "
                    f"Nearest depot is {nearest_depot} at {nearest_km:.2f} km."
                ),
            }
        ]

    valid_pairs: list[CandidatePair] = []
    failure_reasons: dict[str, set[str]] = {}

    def record_failure(rule_code: str, detail: str) -> None:
        failure_reasons.setdefault(rule_code, set()).add(detail)

    for depot_code, _ in eligible_depots:
        d_to_p, p_to_d, total_km, est_hours = estimate_trip(
            depot_code,
            order["pickup_lat"],
            order["pickup_lon"],
            order["drop_lat"],
            order["drop_lon"],
        )

        depot_trucks = [t for t in trucks if t.depot == depot_code]
        depot_drivers = [d for d in drivers if d.depot == depot_code]

        eligible_trucks: list[Truck] = []
        for truck in depot_trucks:
            t_fails = _check_truck_for_order(truck, order)
            if not t_fails:
                eligible_trucks.append(truck)
            else:
                for code, msg in t_fails:
                    record_failure(code, msg)

        eligible_drivers: list[Driver] = []
        for driver in depot_drivers:
            d_fails = _check_driver_for_order(driver, order, est_hours)
            if not d_fails:
                eligible_drivers.append(driver)
            else:
                for code, msg in d_fails:
                    record_failure(code, msg)

        if not eligible_trucks:
            record_failure(
                "NO_ELIGIBLE_TRUCK",
                f"No truck at depot {depot_code} satisfies all order requirements.",
            )
        if not eligible_drivers:
            record_failure(
                "NO_ELIGIBLE_DRIVER",
                f"No driver at depot {depot_code} satisfies all order requirements "
                f"(estimated trip {est_hours:.2f}h).",
            )

        for truck in eligible_trucks:
            for driver in eligible_drivers:
                # Rule 5: GVW > 7,500 kg requires HMV licence
                if (
                    truck.gvw_kg > HMV_GVW_THRESHOLD_KG
                    and driver.licence_class != "HMV"
                ):
                    record_failure(
                        "RULE_5_HMV_LICENCE",
                        f"Truck {truck.truck_id} (gvw_kg={truck.gvw_kg}) requires "
                        f"HMV licence; driver {driver.driver_id} holds {driver.licence_class}",
                    )
                    continue

                valid_pairs.append(
                    CandidatePair(
                        depot=depot_code,
                        driver=driver,
                        truck=truck,
                        depot_to_pickup_km=round(d_to_p, 3),
                        pickup_to_drop_km=round(p_to_d, 3),
                        total_distance_km=round(total_km, 3),
                        estimated_hours=round(est_hours, 4),
                    )
                )

    if valid_pairs:
        return valid_pairs, []

    blocked_by = _summarize_blockers(
        order, eligible_depots, trucks, drivers, failure_reasons
    )
    return [], blocked_by


def _summarize_blockers(
    order: dict[str, Any],
    eligible_depots: list[tuple[str, float]],
    trucks: list[Truck],
    drivers: list[Driver],
    failure_reasons: dict[str, set[str]],
) -> list[dict[str, Any]]:
    """Build concise, rule-ordered explanation of why no valid pair existed."""
    summary: list[dict[str, Any]] = []
    depot_list = ", ".join(code for code, _ in eligible_depots)

    for depot_code, _ in eligible_depots:
        d_to_p, p_to_d, total_km, est_hours = estimate_trip(
            depot_code,
            order["pickup_lat"],
            order["pickup_lon"],
            order["drop_lat"],
            order["drop_lon"],
        )
        depot_trucks = [t for t in trucks if t.depot == depot_code]
        depot_drivers = [d for d in drivers if d.depot == depot_code]

        available_trucks = [
            t for t in depot_trucks if t.status == "available" and not t.is_assigned
        ]
        available_drivers = [
            d for d in depot_drivers if d.on_duty and not d.is_assigned
        ]

        if not available_trucks:
            summary.append(
                {
                    "rule": "RULE_1_AVAILABILITY",
                    "depot": depot_code,
                    "message": f"No available, unassigned trucks at depot {depot_code}.",
                }
            )
        else:
            cap_trucks = [
                t
                for t in available_trucks
                if t.capacity_kg >= order["weight_kg"]
                and t.capacity_m3 >= order["volume_m3"]
            ]
            if not cap_trucks:
                max_kg = max(t.capacity_kg for t in available_trucks)
                max_m3 = max(t.capacity_m3 for t in available_trucks)
                summary.append(
                    {
                        "rule": "RULE_2_CAPACITY",
                        "depot": depot_code,
                        "message": (
                            f"No available truck at {depot_code} can fit "
                            f"{order['weight_kg']} kg / {order['volume_m3']} m3 "
                            f"(max available: {max_kg} kg, {max_m3} m3)."
                        ),
                    }
                )
            else:
                reefer_trucks = (
                    [t for t in cap_trucks if t.refrigerated]
                    if order["temp_controlled"]
                    else cap_trucks
                )
                if order["temp_controlled"] and not reefer_trucks:
                    summary.append(
                        {
                            "rule": "RULE_3_REFRIGERATION",
                            "depot": depot_code,
                            "message": (
                                f"No available refrigerated truck at {depot_code} "
                                f"has capacity for {order['weight_kg']} kg / "
                                f"{order['volume_m3']} m3."
                            ),
                        }
                    )
                elif order["hazmat"] and not any(
                    t.hazmat_approved for t in reefer_trucks
                ):
                    summary.append(
                        {
                            "rule": "RULE_4_HAZMAT",
                            "depot": depot_code,
                            "message": (
                                f"No available hazmat-approved truck at {depot_code} "
                                f"matches capacity/temperature requirements."
                            ),
                        }
                    )

        if not available_drivers:
            summary.append(
                {
                    "rule": "RULE_1_AVAILABILITY",
                    "depot": depot_code,
                    "message": f"No on-duty, unassigned drivers at depot {depot_code}.",
                }
            )
        else:
            hours_ok = [
                d
                for d in available_drivers
                if d.hours_driven_today + est_hours <= MAX_DAILY_DRIVING_HOURS + 1e-9
            ]
            if not hours_ok:
                min_driven = min(d.hours_driven_today for d in available_drivers)
                summary.append(
                    {
                        "rule": "RULE_7_DRIVER_HOURS",
                        "depot": depot_code,
                        "message": (
                            f"Estimated trip is {est_hours:.2f}h ({total_km:.1f} km); "
                            f"all on-duty unassigned drivers at {depot_code} "
                            f"(lowest hours_driven_today={min_driven:.2f}h) would "
                            f"exceed {MAX_DAILY_DRIVING_HOURS}h."
                        ),
                    }
                )
            elif order["hazmat"] and not any(d.hazmat_certified for d in hours_ok):
                summary.append(
                    {
                        "rule": "RULE_4_HAZMAT",
                        "depot": depot_code,
                        "message": (
                            f"No on-duty, unassigned, hazmat-certified driver at "
                            f"{depot_code} has sufficient remaining hours "
                            f"({est_hours:.2f}h needed)."
                        ),
                    }
                )

    if not summary and "RULE_5_HMV_LICENCE" in failure_reasons:
        summary.append(
            {
                "rule": "RULE_5_HMV_LICENCE",
                "depot": depot_list,
                "message": (
                    f"Eligible trucks at {depot_list} exceed {HMV_GVW_THRESHOLD_KG} kg GVW "
                    f"and require an HMV-licensed driver who also satisfies all other "
                    f"order rules (e.g., hazmat certification and remaining hours)."
                ),
            }
        )

    if not summary:
        summary.append(
            {
                "rule": "RULE_6_SAME_DEPOT",
                "depot": depot_list,
                "message": (
                    f"No single depot ({depot_list}) had a mutually compatible "
                    f"driver and truck pair."
                ),
            }
        )

    return summary
