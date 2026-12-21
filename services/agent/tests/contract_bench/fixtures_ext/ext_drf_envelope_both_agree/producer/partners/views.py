from rest_framework.decorators import api_view

from core.responses import api_response
from .models import Partner


@api_view(["GET"])
def partners(request):
    return api_response(success=True, data=[{"id": p.id, "name": p.name} for p in Partner.objects.all()])
