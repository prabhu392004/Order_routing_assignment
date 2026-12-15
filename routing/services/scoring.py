"""Dispatcher scoring rule to pick the best valid (driver, truck) pair."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from routing.constants import HMV_GVW_THRESHOLD_KG, MAX_DAILY_DRIVING_HOURS
from routing.services.rules import CandidatePair


@dataclass(frozen=True)
class ScoredCandidate:
    """A valid pair paired with its penalty score and human-readable explanation."""

    candidate: CandidatePair
    score: float
    breakdown: dict[str, float]
    reason: str


def score_candidate(
    candidate: CandidatePair, order: dict[str, Any]
) -> ScoredCandidate:
    """
    Compute a transparent penalty score (lower is better) for a valid pair.

    Dispatcher goals encoded:
    1. Right-size the truck: penalize unused weight and volume capacity so large
       trucks are saved for large orders.
    2. Preserve scarce truck capabilities: penalize using refrigerated or
       hazmat-approved trucks when the order does not require them.
    3. Preserve scarce driver credentials: penalize using hazmat-certified
       drivers on non-hazmat orders, and HMV drivers on <=7500 kg trucks.
    4. Route express orders with top-rated drivers: strongly reward higher
       driver rating for express orders (and moderately for standard orders).
    5. Prefer closer depots and drivers with more remaining daily hours.
    """
    truck = candidate.truck
    driver = candidate.driver

    weight_waste_ratio = (truck.capacity_kg - order["weight_kg"]) / truck.capacity_kg
    volume_waste_ratio = (truck.capacity_m3 - order["volume_m3"]) / truck.capacity_m3
    capacity_waste_penalty = ((weight_waste_ratio + volume_waste_ratio) / 2.0) * 40.0

    unneeded_reefer_penalty = (
        15.0 if (truck.refrigerated and not order["temp_controlled"]) else 0.0
    )
    unneeded_hazmat_truck_penalty = (
        10.0 if (truck.hazmat_approved and not order["hazmat"]) else 0.0
    )
    unneeded_hazmat_driver_penalty = (
        12.0 if (driver.hazmat_certified and not order["hazmat"]) else 0.0
    )
    unneeded_hmv_penalty = (
        8.0
        if (driver.licence_class == "HMV" and truck.gvw_kg <= HMV_GVW_THRESHOLD_KG)
        else 0.0
    )

    rating_weight = 15.0 if order["priority"] == "express" else 4.0
    rating_penalty = max(0.0, 5.0 - driver.rating) * rating_weight

    deadhead_penalty = candidate.depot_to_pickup_km * 0.15
    hours_utilization_penalty = (
        (driver.hours_driven_today + candidate.estimated_hours)
        / MAX_DAILY_DRIVING_HOURS
    ) * 5.0

    breakdown = {
        "capacity_waste_penalty": round(capacity_waste_penalty, 3),
        "unneeded_reefer_penalty": round(unneeded_reefer_penalty, 3),
        "unneeded_hazmat_truck_penalty": round(unneeded_hazmat_truck_penalty, 3),
        "unneeded_hazmat_driver_penalty": round(unneeded_hazmat_driver_penalty, 3),
        "unneeded_hmv_penalty": round(unneeded_hmv_penalty, 3),
        "rating_penalty": round(rating_penalty, 3),
        "deadhead_penalty": round(deadhead_penalty, 3),
        "hours_utilization_penalty": round(hours_utilization_penalty, 3),
    }
    total_score = round(sum(breakdown.values()), 4)

    notes: list[str] = [
        f"truck {truck.truck_id} ({truck.truck_type}, "
        f"{order['weight_kg']}/{truck.capacity_kg} kg, "
        f"{order['volume_m3']}/{truck.capacity_m3} m3)"
    ]
    if not order["temp_controlled"] and not truck.refrigerated:
        notes.append("conserved refrigerated fleet")
    if not order["hazmat"] and not driver.hazmat_certified:
        notes.append("conserved hazmat-certified drivers")
    if truck.gvw_kg <= HMV_GVW_THRESHOLD_KG and driver.licence_class == "LMV":
        notes.append("conserved HMV drivers")
    if order["priority"] == "express":
        notes.append(f"prioritized rating {driver.rating:.1f} for express order")
    else:
        notes.append(f"driver rating {driver.rating:.1f}")
    notes.append(
        f"depot {candidate.depot} ({candidate.depot_to_pickup_km:.1f} km to pickup, "
        f"est. {candidate.estimated_hours:.2f}h trip)"
    )

    reason = f"Selected {driver.driver_id} ({driver.name}) + {'; '.join(notes)}."
    return ScoredCandidate(
        candidate=candidate,
        score=total_score,
        breakdown=breakdown,
        reason=reason,
    )


def select_best_pair(
    candidates: list[CandidatePair], order: dict[str, Any]
) -> ScoredCandidate:
    """Score all valid pairs and choose the lowest-penalty pair deterministically."""
    scored = [score_candidate(c, order) for c in candidates]
    scored.sort(
        key=lambda sc: (
            sc.score,
            sc.candidate.depot_to_pickup_km,
            -sc.candidate.driver.rating,
            sc.candidate.truck.truck_id,
            sc.candidate.driver.driver_id,
        )
    )
    return scored[0]
