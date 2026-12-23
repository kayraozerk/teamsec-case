from django.db import connection
from django.http import JsonResponse
from django.views.decorators.http import require_GET
from rest_framework.exceptions import NotFound
from rest_framework.permissions import AllowAny
from rest_framework.views import APIView


@require_GET
def health(request):
    """Unauthenticated liveness + DB check (the only public URL, plan §7.5)."""
    with connection.cursor() as cur:
        cur.execute("SELECT 1")
        cur.fetchone()
    return JsonResponse({"status": "ok", "service": "web", "db": connection.vendor})


class UnknownPath(APIView):
    """Any other /api/ URL, any method: 404 in the error envelope instead of Django's HTML."""

    # NEDEN no authentication: there is nothing to protect, and no key lookup is needed.
    authentication_classes = []
    permission_classes = [AllowAny]

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        raise NotFound
