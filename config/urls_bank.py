from django.urls import include, path

urlpatterns = [
    path("bank/", include("external_bank.urls")),
]
