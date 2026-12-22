from django.urls import path

from external_bank import views

urlpatterns = [
    path("health", views.health, name="bank-health"),
]
