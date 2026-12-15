"""URL routing for the routing app."""

from django.urls import re_path

from routing.views import (
    AssignmentCompleteView,
    AssignmentDetailView,
    AssignmentListView,
    DriverListView,
    HealthView,
    RouteOrderBatchView,
    RouteOrderView,
    TruckListView,
)

urlpatterns = [
    re_path(r"^health/?$", HealthView.as_view(), name="health"),
    re_path(r"^drivers/?$", DriverListView.as_view(), name="drivers-list"),
    re_path(r"^trucks/?$", TruckListView.as_view(), name="trucks-list"),
    re_path(r"^orders/route/?$", RouteOrderView.as_view(), name="orders-route"),
    re_path(
        r"^orders/route-batch/?$",
        RouteOrderBatchView.as_view(),
        name="orders-route-batch",
    ),
    re_path(r"^assignments/?$", AssignmentListView.as_view(), name="assignments-list"),
    re_path(
        r"^assignments/(?P<order_id>[^/]+)/complete/?$",
        AssignmentCompleteView.as_view(),
        name="assignments-complete",
    ),
    re_path(
        r"^assignments/(?P<order_id>[^/]+)/?$",
        AssignmentDetailView.as_view(),
        name="assignments-detail",
    ),
]
