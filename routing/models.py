"""Database models for drivers, trucks, and order assignments."""

from django.db import models
from django.db.models import Q


class Driver(models.Model):
    """Represents a delivery driver stationed at a depot."""

    driver_id = models.CharField(max_length=32, primary_key=True)
    name = models.CharField(max_length=120)
    licence_class = models.CharField(max_length=10)
    hazmat_certified = models.BooleanField(default=False)
    depot = models.CharField(max_length=10, db_index=True)
    hours_driven_today = models.FloatField(default=0.0)
    on_duty = models.BooleanField(default=True)
    rating = models.FloatField(default=4.0)
    is_assigned = models.BooleanField(default=False, db_index=True)

    class Meta:
        ordering = ["driver_id"]

    def __str__(self) -> str:
        return f"{self.driver_id} ({self.name}, {self.depot})"


class Truck(models.Model):
    """Represents a delivery truck stationed at a depot."""

    truck_id = models.CharField(max_length=32, primary_key=True)
    truck_type = models.CharField(max_length=32)
    capacity_kg = models.FloatField()
    capacity_m3 = models.FloatField()
    gvw_kg = models.FloatField()
    refrigerated = models.BooleanField(default=False)
    hazmat_approved = models.BooleanField(default=False)
    depot = models.CharField(max_length=10, db_index=True)
    status = models.CharField(max_length=32, default="available")
    is_assigned = models.BooleanField(default=False, db_index=True)

    class Meta:
        ordering = ["truck_id"]

    def __str__(self) -> str:
        return f"{self.truck_id} ({self.truck_type}, {self.depot})"


class Assignment(models.Model):
    """Represents a routed order assignment linking an order to a driver and truck."""

    STATUS_ASSIGNED = "assigned"
    STATUS_COMPLETED = "completed"
    STATUS_CANCELLED = "cancelled"
    STATUS_CHOICES = [
        (STATUS_ASSIGNED, "Assigned"),
        (STATUS_COMPLETED, "Completed"),
        (STATUS_CANCELLED, "Cancelled"),
    ]

    order_id = models.CharField(max_length=64, unique=True, db_index=True)
    customer = models.CharField(max_length=120, blank=True, default="")
    depot = models.CharField(max_length=10)
    driver = models.ForeignKey(
        Driver, on_delete=models.PROTECT, related_name="assignments"
    )
    truck = models.ForeignKey(
        Truck, on_delete=models.PROTECT, related_name="assignments"
    )
    status = models.CharField(
        max_length=16, choices=STATUS_CHOICES, default=STATUS_ASSIGNED, db_index=True
    )

    depot_to_pickup_km = models.FloatField()
    pickup_to_drop_km = models.FloatField()
    total_distance_km = models.FloatField()
    estimated_hours = models.FloatField()
    score = models.FloatField()
    reason = models.TextField()
    score_breakdown = models.JSONField(default=dict)

    order_payload = models.JSONField(default=dict)
    request_hash = models.CharField(max_length=64)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at", "order_id"]
        constraints = [
            models.UniqueConstraint(
                fields=["driver"],
                condition=Q(status="assigned"),
                name="unique_active_driver_assignment",
            ),
            models.UniqueConstraint(
                fields=["truck"],
                condition=Q(status="assigned"),
                name="unique_active_truck_assignment",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.order_id} -> {self.driver_id}/{self.truck_id} ({self.status})"
