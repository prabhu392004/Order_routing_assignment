"""DRF serializers for fleet inspection and strict order validation."""

from __future__ import annotations

import math
from typing import Any

from rest_framework import serializers

from routing.constants import MAX_DAILY_DRIVING_HOURS, VALID_PRIORITIES
from routing.models import Driver, Truck


class DriverSerializer(serializers.ModelSerializer):
    """Serializer for Driver state."""

    available = serializers.SerializerMethodField()
    remaining_hours_today = serializers.SerializerMethodField()

    class Meta:
        model = Driver
        fields = [
            "driver_id",
            "name",
            "licence_class",
            "hazmat_certified",
            "depot",
            "hours_driven_today",
            "remaining_hours_today",
            "on_duty",
            "rating",
            "is_assigned",
            "available",
        ]

    def get_available(self, obj: Driver) -> bool:
        return bool(obj.on_duty and not obj.is_assigned)

    def get_remaining_hours_today(self, obj: Driver) -> float:
        return round(max(0.0, MAX_DAILY_DRIVING_HOURS - obj.hours_driven_today), 4)


class TruckSerializer(serializers.ModelSerializer):
    """Serializer for Truck state."""

    type = serializers.CharField(source="truck_type")
    available = serializers.SerializerMethodField()

    class Meta:
        model = Truck
        fields = [
            "truck_id",
            "type",
            "capacity_kg",
            "capacity_m3",
            "gvw_kg",
            "refrigerated",
            "hazmat_approved",
            "depot",
            "status",
            "is_assigned",
            "available",
        ]

    def get_available(self, obj: Truck) -> bool:
        return bool(obj.status == "available" and not obj.is_assigned)


class StrictFloatField(serializers.FloatField):
    """FloatField that rejects booleans and non-finite floats (NaN/Inf)."""

    def to_internal_value(self, data: Any) -> float:
        if isinstance(data, bool):
            self.fail("invalid")
        value = super().to_internal_value(data)
        if not math.isfinite(value):
            self.fail("invalid")
        return value


class OrderInputSerializer(serializers.Serializer):
    """Strict input validation for incoming routing orders."""

    order_id = serializers.CharField(max_length=64, allow_blank=False, trim_whitespace=True)
    customer = serializers.CharField(
        max_length=120, required=False, allow_blank=True, default=""
    )
    pickup_lat = StrictFloatField(min_value=-90.0, max_value=90.0)
    pickup_lon = StrictFloatField(min_value=-180.0, max_value=180.0)
    drop_lat = StrictFloatField(min_value=-90.0, max_value=90.0)
    drop_lon = StrictFloatField(min_value=-180.0, max_value=180.0)
    weight_kg = StrictFloatField()
    volume_m3 = StrictFloatField()
    temp_controlled = serializers.BooleanField(required=False, default=False)
    hazmat = serializers.BooleanField(required=False, default=False)
    priority = serializers.CharField()

    def validate_weight_kg(self, value: float) -> float:
        if value <= 0:
            raise serializers.ValidationError("weight_kg must be greater than 0.")
        return value

    def validate_volume_m3(self, value: float) -> float:
        if value <= 0:
            raise serializers.ValidationError("volume_m3 must be greater than 0.")
        return value

    def validate_priority(self, value: str) -> str:
        normalized = value.strip().lower()
        if normalized not in VALID_PRIORITIES:
            raise serializers.ValidationError(
                f"Unknown priority '{value}'. Must be one of: {', '.join(VALID_PRIORITIES)}."
            )
        return normalized
