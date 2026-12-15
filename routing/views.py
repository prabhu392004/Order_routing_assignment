"""REST API views for order routing, fleet state, and assignment lifecycle."""

from __future__ import annotations

from typing import Any

from rest_framework import status
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from routing.data_loader import ensure_seed_data_loaded
from routing.models import Assignment, Driver, Truck
from routing.serializers import (
    DriverSerializer,
    OrderInputSerializer,
    TruckSerializer,
)
from routing.services.router import (
    AssignmentNotFoundError,
    RoutingConflictError,
    batch_sort_key,
    cancel_assignment,
    complete_assignment,
    route_single_order,
    serialize_assignment_result,
)


def _parse_bool_query(raw: str | None) -> bool | None:
    if raw is None:
        return None
    val = raw.strip().lower()
    if val in ("true", "1", "yes"):
        return True
    if val in ("false", "0", "no"):
        return False
    return None


class HealthView(APIView):
    """GET /health - Service health and loaded fleet counts."""

    def get(self, request: Request) -> Response:
        ensure_seed_data_loaded()
        return Response(
            {
                "status": "ok",
                "drivers_total": Driver.objects.count(),
                "trucks_total": Truck.objects.count(),
                "open_assignments": Assignment.objects.filter(
                    status=Assignment.STATUS_ASSIGNED
                ).count(),
            },
            status=status.HTTP_200_OK,
        )


class DriverListView(APIView):
    """GET /drivers - List drivers with optional ?available=true|false filter."""

    def get(self, request: Request) -> Response:
        ensure_seed_data_loaded()
        qs = Driver.objects.all()
        available_param = request.query_params.get("available")
        if available_param is not None:
            parsed = _parse_bool_query(available_param)
            if parsed is None:
                return Response(
                    {"error": "Query parameter 'available' must be true or false."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if parsed:
                qs = qs.filter(on_duty=True, is_assigned=False)
            else:
                qs = qs.exclude(on_duty=True, is_assigned=False)

        depot = request.query_params.get("depot")
        if depot:
            qs = qs.filter(depot=depot.strip().upper())

        serializer = DriverSerializer(qs, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)


class TruckListView(APIView):
    """GET /trucks - List trucks with optional ?available=true|false filter."""

    def get(self, request: Request) -> Response:
        ensure_seed_data_loaded()
        qs = Truck.objects.all()
        available_param = request.query_params.get("available")
        if available_param is not None:
            parsed = _parse_bool_query(available_param)
            if parsed is None:
                return Response(
                    {"error": "Query parameter 'available' must be true or false."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if parsed:
                qs = qs.filter(status="available", is_assigned=False)
            else:
                qs = qs.exclude(status="available", is_assigned=False)

        depot = request.query_params.get("depot")
        if depot:
            qs = qs.filter(depot=depot.strip().upper())

        serializer = TruckSerializer(qs, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)


class RouteOrderView(APIView):
    """POST /orders/route - Validate and route a single order."""

    def post(self, request: Request) -> Response:
        ensure_seed_data_loaded()
        if not isinstance(request.data, dict):
            return Response(
                {"error": "Expected a JSON object representing an order."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = OrderInputSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(
                {"error": "Invalid order input", "details": serializer.errors},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            result = route_single_order(serializer.validated_data)
        except RoutingConflictError as exc:
            return Response(
                {"error": exc.message, "code": exc.code},
                status=status.HTTP_409_CONFLICT,
            )

        if not result["routed"]:
            return Response(result, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

        http_status = (
            status.HTTP_200_OK
            if result.get("idempotent_replay")
            else status.HTTP_201_CREATED
        )
        return Response(result, status=http_status)


class RouteOrderBatchView(APIView):
    """POST /orders/route-batch - Route multiple orders in priority/scarcity order."""

    def post(self, request: Request) -> Response:
        ensure_seed_data_loaded()
        raw_data = request.data
        if isinstance(raw_data, dict):
            orders_raw = raw_data.get("orders")
        elif isinstance(raw_data, list):
            orders_raw = raw_data
        else:
            orders_raw = None

        if not isinstance(orders_raw, list) or len(orders_raw) == 0:
            return Response(
                {
                    "error": (
                        "Expected a non-empty JSON list of orders or "
                        '{"orders": [...]}'
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        results_by_index: list[dict[str, Any] | None] = [None] * len(orders_raw)
        valid_indexed: list[tuple[int, dict[str, Any]]] = []

        for idx, item in enumerate(orders_raw):
            if not isinstance(item, dict):
                results_by_index[idx] = {
                    "batch_index": idx,
                    "order_id": None,
                    "routed": False,
                    "status": "invalid",
                    "errors": {"non_field_errors": ["Order item must be a JSON object."]},
                }
                continue

            serializer = OrderInputSerializer(data=item)
            if not serializer.is_valid():
                results_by_index[idx] = {
                    "batch_index": idx,
                    "order_id": item.get("order_id"),
                    "routed": False,
                    "status": "invalid",
                    "errors": serializer.errors,
                }
                continue

            valid_indexed.append((idx, serializer.validated_data))

        sorted_valid = sorted(valid_indexed, key=batch_sort_key)
        processing_order: list[str] = []

        routed_count = 0
        unroutable_count = 0
        conflict_count = 0
        invalid_count = sum(1 for r in results_by_index if r is not None)

        for idx, order_data in sorted_valid:
            processing_order.append(order_data["order_id"])
            try:
                outcome = route_single_order(order_data)
                outcome["batch_index"] = idx
                if outcome["routed"]:
                    routed_count += 1
                else:
                    outcome["status"] = "unroutable"
                    unroutable_count += 1
                results_by_index[idx] = outcome
            except RoutingConflictError as exc:
                conflict_count += 1
                results_by_index[idx] = {
                    "batch_index": idx,
                    "order_id": order_data["order_id"],
                    "routed": False,
                    "status": "conflict",
                    "error": exc.message,
                    "code": exc.code,
                }

        return Response(
            {
                "summary": {
                    "total": len(orders_raw),
                    "routed": routed_count,
                    "unroutable": unroutable_count,
                    "invalid": invalid_count,
                    "conflict": conflict_count,
                },
                "processing_order": processing_order,
                "results": results_by_index,
            },
            status=status.HTTP_200_OK,
        )


class AssignmentListView(APIView):
    """GET /assignments - List assignments with optional ?status= filter."""

    def get(self, request: Request) -> Response:
        ensure_seed_data_loaded()
        qs = Assignment.objects.select_related("driver", "truck").all()
        status_filter = request.query_params.get("status")
        if status_filter:
            normalized = status_filter.strip().lower()
            valid_statuses = {
                Assignment.STATUS_ASSIGNED,
                Assignment.STATUS_COMPLETED,
                Assignment.STATUS_CANCELLED,
            }
            if normalized not in valid_statuses:
                return Response(
                    {
                        "error": (
                            f"Invalid status '{status_filter}'. Must be one of: "
                            f"{', '.join(sorted(valid_statuses))}."
                        )
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )
            qs = qs.filter(status=normalized)

        data = [serialize_assignment_result(item) for item in qs]
        return Response(data, status=status.HTTP_200_OK)


class AssignmentDetailView(APIView):
    """GET / DELETE /assignments/{order_id}."""

    def get(self, request: Request, order_id: str) -> Response:
        ensure_seed_data_loaded()
        assignment = (
            Assignment.objects.select_related("driver", "truck")
            .filter(order_id=order_id)
            .first()
        )
        if not assignment:
            return Response(
                {"error": f"Assignment for order '{order_id}' not found."},
                status=status.HTTP_404_NOT_FOUND,
            )
        return Response(
            serialize_assignment_result(assignment), status=status.HTTP_200_OK
        )

    def delete(self, request: Request, order_id: str) -> Response:
        ensure_seed_data_loaded()
        try:
            result = cancel_assignment(order_id)
        except AssignmentNotFoundError as exc:
            return Response(
                {"error": str(exc)}, status=status.HTTP_404_NOT_FOUND
            )
        except RoutingConflictError as exc:
            return Response(
                {"error": exc.message, "code": exc.code},
                status=status.HTTP_409_CONFLICT,
            )
        return Response(result, status=status.HTTP_200_OK)


class AssignmentCompleteView(APIView):
    """POST /assignments/{order_id}/complete - Mark delivered and update hours."""

    def post(self, request: Request, order_id: str) -> Response:
        ensure_seed_data_loaded()
        try:
            result = complete_assignment(order_id)
        except AssignmentNotFoundError as exc:
            return Response(
                {"error": str(exc)}, status=status.HTTP_404_NOT_FOUND
            )
        except RoutingConflictError as exc:
            return Response(
                {"error": exc.message, "code": exc.code},
                status=status.HTTP_409_CONFLICT,
            )
        return Response(result, status=status.HTTP_200_OK)
