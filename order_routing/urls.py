"""URL configuration for order_routing project."""

from django.urls import include, path

urlpatterns = [
    path("", include("routing.urls")),
]
