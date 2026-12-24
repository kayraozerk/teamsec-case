from django.contrib.auth.views import LoginView, LogoutView
from django.urls import path

from dashboard import views
from dashboard.forms import LoginForm

app_name = "dashboard"

login = LoginView.as_view(
    template_name="dashboard/login.html",
    authentication_form=LoginForm,
    redirect_authenticated_user=True,
)

# NEDEN no tenant in any address: it comes from the logged-in user only.
urlpatterns = [
    path("", views.home, name="home"),
    # NEDEN Django's own views: they check that `next` stays on this site, renew the session id at
    # login and accept logout only as POST.
    path("login", login, name="login"),
    path("logout", LogoutView.as_view(), name="logout"),
    path("dashboard/<str:loan_type>/loans", views.loans, name="loans"),
    path("dashboard/<str:loan_type>/installments", views.installments, name="installments"),
    path("dashboard/<str:loan_type>/profile", views.profile, name="profile"),
    path("dashboard/<str:loan_type>/validation", views.validation, name="validation"),
    path("dashboard/<str:loan_type>/history", views.history, name="history"),
    path("dashboard/<str:loan_type>/mappings", views.mappings, name="mappings"),
    path("dashboard/<str:loan_type>/upload", views.upload, name="upload"),
    path("dashboard/<str:loan_type>/sync", views.sync, name="sync"),
    path("dashboard/<str:loan_type>/status", views.status, name="status"),
]
