"""Transactional routing engine with idempotency, concurrency safety, and batch ordering."""

from __future__ import annotations

import hashlib
import json
import threading
from typing import Any

from django.db import transaction
from django.utils import timezone

from routing.models import Assignment, Driver, Truck
from routing.services.rules import evaluate_order_candidates
from routing.services.scoring import select_best_pair

# Process-local lock serializing state-mutating routing operations cleanly on SQLite
# while transaction.atomic() + select_for_update() handle multi-worker DBs like Postgres.
_ROUTING_LOCK = threading.RLock()


class RoutingConflictError(Exception):
    """Raised when an order_id or assignment transition conflicts with existing state."""

    def __init__(self, message: str, code: str = "conflict"):
        super().__init__(message)
        self.message = message
        self.code = code


class AssignmentNotFoundError(Exception):
    """Raised when an assignment for the given order_id does not exist."""


def compute_order_hash(order: dict[str, Any]) -> str:
    """Deterministic SHA-256 hash of normalized order fields for idempotency checks."""
    canonical = {
        "order_id": order["order_id"],
        "customer": order.get("customer", ""),
        "pickup_lat": round(float(order["pickup_lat"]), 6),
        "pickup_lon": round(float(order["pickup_lon"]), 6),
        "drop_lat": round(float(order["drop_lat"]), 6),
        "drop_lon": round(float(order["drop_lon"]), 6),
        "weight_kg": round(float(order["weight_kg"]), 4),
        "volume_m3": round(float(order["volume_m3"]), 4),
        "temp_controlled": bool(order["temp_controlled"]),
        "hazmat": bool(order["hazmat"]),
        "priority": str(order["priority"]).lower(),
    }
    encoded = json.dumps(canonical, sort_keys=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def serialize_assignment_result(
    assignment: Assignment, *, idempotent_replay: bool = False
) -> dict[str, Any]:
    """Convert an Assignment model instance to API dictionary payload."""
    return {
        "order_id": assignment.order_id,
        "customer": assignment.customer,
        "routed": True,
        "status": assignment.status,
        "idempotent_replay": idempotent_replay,
        "depot": assignment.depot,
        "driver": {
            "driver_id": assignment.driver.driver_id,
            "name": assignment.driver.name,
            "licence_class": assignment.driver.licence_class,
            "hazmat_certified": assignment.driver.hazmat_certified,
            "depot": assignment.driver.depot,
            "hours_driven_today": round(assignment.driver.hours_driven_today, 4),
            "rating": assignment.driver.rating,
        },
        "truck": {
            "truck_id": assignment.truck.truck_id,
            "type": assignment.truck.truck_type,
            "capacity_kg": assignment.truck.capacity_kg,
            "capacity_m3": assignment.truck.capacity_m3,
            "gvw_kg": assignment.truck.gvw_kg,
            "refrigerated": assignment.truck.refrigerated,
            "hazmat_approved": assignment.truck.hazmat_approved,
            "depot": assignment.truck.depot,
        },
        "depot_to_pickup_km": assignment.depot_to_pickup_km,
        "pickup_to_drop_km": assignment.pickup_to_drop_km,
        "distance_km": assignment.total_distance_km,
        "estimated_hours": assignment.estimated_hours,
        "score": assignment.score,
        "score_breakdown": assignment.score_breakdown,
        "reason": assignment.reason,
        "created_at": assignment.created_at.isoformat(),
        "completed_at": (
            assignment.completed_at.isoformat() if assignment.completed_at else None
        ),
        "cancelled_at": (
            assignment.cancelled_at.isoformat() if assignment.cancelled_at else None
        ),
    }


def route_single_order(order: dict[str, Any]) -> dict[str, Any]:
    """
    Route one validated order atomically.

    Handles idempotent retries, concurrency locking, rule evaluation, and scoring.
    Returns a dict with `routed: True` on success or `routed: False` with `blocked_by`.
    """
    order_hash = compute_order_hash(order)

    with _ROUTING_LOCK:
        with transaction.atomic():
            existing = (
                Assignment.objects.select_for_update()
                .select_related("driver", "truck")
                .filter(order_id=order["order_id"])
                .first()
            )
            if existing and existing.status in (
                Assignment.STATUS_ASSIGNED,
                Assignment.STATUS_COMPLETED,
            ):
                if existing.request_hash == order_hash:
                    return serialize_assignment_result(
                        existing, idempotent_replay=True
                    )
                raise RoutingConflictError(
                    f"Order '{order['order_id']}' already has an active or completed "
                    f"assignment with different order details.",
                    code="order_payload_conflict",
                )

            drivers = list(Driver.objects.select_for_update().all())
            trucks = list(Truck.objects.select_for_update().all())

            candidates, blocked_by = evaluate_order_candidates(
                order, drivers, trucks
            )
            if not candidates:
                return {
                    "order_id": order["order_id"],
                    "routed": False,
                    "reason": "; ".join(item["message"] for item in blocked_by),
                    "blocked_by": blocked_by,
                }

            best = select_best_pair(candidates, order)
            chosen = best.candidate

            Driver.objects.filter(pk=chosen.driver.pk).update(is_assigned=True)
            Truck.objects.filter(pk=chosen.truck.pk).update(is_assigned=True)
            chosen.driver.is_assigned = True
            chosen.truck.is_assigned = True

            defaults = {
                "customer": order.get("customer", ""),
                "depot": chosen.depot,
                "driver": chosen.driver,
                "truck": chosen.truck,
                "status": Assignment.STATUS_ASSIGNED,
                "depot_to_pickup_km": chosen.depot_to_pickup_km,
                "pickup_to_drop_km": chosen.pickup_to_drop_km,
                "total_distance_km": chosen.total_distance_km,
                "estimated_hours": chosen.estimated_hours,
                "score": best.score,
                "reason": best.reason,
                "score_breakdown": best.breakdown,
                "order_payload": order,
                "request_hash": order_hash,
                "completed_at": None,
                "cancelled_at": None,
            }
            assignment, _ = Assignment.objects.update_or_create(
                order_id=order["order_id"],
                defaults=defaults,
            )
            return serialize_assignment_result(assignment, idempotent_replay=False)


def batch_sort_key(indexed_order: tuple[int, dict[str, Any]]) -> tuple[Any, ...]:
    """
    Order batch items so scarce and urgent orders get priority access to the fleet:
    1. Express before standard.
    2. Hazmat + temp_controlled before single-constraint before unconstrained.
    3. Larger weight and volume first (harder to fit).
    4. Original caller order for deterministic tie-breaking.
    """
    idx, order = indexed_order
    priority_rank = 0 if order["priority"] == "express" else 1
    constraint_count = int(bool(order["hazmat"])) + int(bool(order["temp_controlled"]))
    hazmat_rank = 0 if order["hazmat"] else 1
    temp_rank = 0 if order["temp_controlled"] else 1
    return (
        priority_rank,
        -constraint_count,
        hazmat_rank,
        temp_rank,
        -float(order["weight_kg"]),
        -float(order["volume_m3"]),
        idx,
    )


def cancel_assignment(order_id: str) -> dict[str, Any]:
    """Cancel an assigned order and release its driver and truck."""
    with _ROUTING_LOCK:
        with transaction.atomic():
            assignment = (
                Assignment.objects.select_for_update()
                .select_related("driver", "truck")
                .filter(order_id=order_id)
                .first()
            )
            if not assignment:
                raise AssignmentNotFoundError(
                    f"Assignment for order '{order_id}' not found."
                )
            if assignment.status == Assignment.STATUS_COMPLETED:
                raise RoutingConflictError(
                    f"Order '{order_id}' is already completed and cannot be cancelled.",
                    code="already_completed",
                )
            if assignment.status == Assignment.STATUS_CANCELLED:
                return {
                    "order_id": assignment.order_id,
                    "status": assignment.status,
                    "already_cancelled": True,
                    "driver_released": assignment.driver_id,
                    "truck_released": assignment.truck_id,
                }

            assignment.status = Assignment.STATUS_CANCELLED
            assignment.cancelled_at = timezone.now()
            assignment.save(update_fields=["status", "cancelled_at", "updated_at"])

            Driver.objects.filter(pk=assignment.driver_id).update(is_assigned=False)
            Truck.objects.filter(pk=assignment.truck_id).update(is_assigned=False)

            return {
                "order_id": assignment.order_id,
                "status": assignment.status,
                "already_cancelled": False,
                "driver_released": assignment.driver_id,
                "truck_released": assignment.truck_id,
            }


def complete_assignment(order_id: str) -> dict[str, Any]:
    """Mark an assignment completed, release truck & driver, and add trip hours to driver."""
    with _ROUTING_LOCK:
        with transaction.atomic():
            assignment = (
                Assignment.objects.select_for_update()
                .select_related("driver", "truck")
                .filter(order_id=order_id)
                .first()
            )
            if not assignment:
                raise AssignmentNotFoundError(
                    f"Assignment for order '{order_id}' not found."
                )
            if assignment.status == Assignment.STATUS_CANCELLED:
                raise RoutingConflictError(
                    f"Order '{order_id}' was cancelled and cannot be completed.",
                    code="already_cancelled",
                )
            if assignment.status == Assignment.STATUS_COMPLETED:
                return {
                    "order_id": assignment.order_id,
                    "status": assignment.status,
                    "already_completed": True,
                    "driver_id": assignment.driver_id,
                    "driver_hours_driven_today": round(
                        assignment.driver.hours_driven_today, 4
                    ),
                    "truck_released": assignment.truck_id,
                }

            driver = Driver.objects.select_for_update().get(pk=assignment.driver_id)
            driver.hours_driven_today = round(
                driver.hours_driven_today + assignment.estimated_hours, 4
            )
            driver.is_assigned = False
            driver.save(update_fields=["hours_driven_today", "is_assigned"])

            Truck.objects.filter(pk=assignment.truck_id).update(is_assigned=False)

            assignment.status = Assignment.STATUS_COMPLETED
            assignment.completed_at = timezone.now()
            assignment.save(update_fields=["status", "completed_at", "updated_at"])

            return {
                "order_id": assignment.order_id,
                "status": assignment.status,
                "already_completed": False,
                "driver_id": driver.driver_id,
                "trip_hours_added": assignment.estimated_hours,
                "driver_hours_driven_today": driver.hours_driven_today,
                "truck_released": assignment.truck_id,
            }
