from django.urls import path

from external_bank import views

urlpatterns = [
    path("health", views.health, name="bank-health"),
    path("<str:tenant>/<str:loan_type>/uploads", views.uploads, name="bank-uploads"),
    path("<str:tenant>/<str:loan_type>/current", views.current, name="bank-current"),
    path("<str:tenant>/<str:loan_type>/current/manifest", views.manifest, name="bank-manifest"),
    path(
        "<str:tenant>/<str:loan_type>/snapshots/<int:version>/<str:filename>",
        views.snapshot,
        name="bank-snapshot",
    ),
]
