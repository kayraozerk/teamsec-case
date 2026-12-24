from django.urls import path, re_path

from api import read_views, sync_views, views

urlpatterns = [
    path("health", views.health, name="health"),
    # NEDEN `/?$`: with and without trailing slash, never a 301 redirect.
    re_path(r"^data/?$", read_views.DataView.as_view(), name="data"),
    re_path(r"^profiling/?$", read_views.ProfilingView.as_view(), name="profiling"),
    re_path(r"^jobs/?$", read_views.JobsView.as_view(), name="jobs"),
    re_path(r"^validation/?$", read_views.ValidationView.as_view(), name="validation"),
    re_path(r"^llm-mappings/?$", read_views.LlmMappingsView.as_view(), name="llm-mappings"),
    re_path(r"^sync/?$", sync_views.SyncView.as_view(), name="sync"),
    re_path(r"^sync/(?P<job_id>[^/]+)/?$", sync_views.SyncJobView.as_view(), name="sync-job"),
    # NEDEN catch-all, LAST on purpose: it matches everything, so add new routes above it.
    re_path(r"^", views.UnknownPath.as_view()),
]
