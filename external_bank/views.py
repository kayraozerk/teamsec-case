from django.conf import settings
from django.http import JsonResponse
from django.views.decorators.http import require_GET


@require_GET
def health(request):
    storage = settings.BANK_STORAGE
    return JsonResponse({"status": "ok", "service": "bank", "storage_exists": storage.exists()})
