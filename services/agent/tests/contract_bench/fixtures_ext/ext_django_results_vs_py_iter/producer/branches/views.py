from django.http import JsonResponse

from .models import Branch


def branch_list(request):
    rows = [{"id": b.id, "city": b.city} for b in Branch.objects.all()]
    return JsonResponse({"results": rows, "count": len(rows)})
