from django.http import JsonResponse
from django.views.decorators.http import require_GET


@require_GET
def course_detail(request, course_id):
    return JsonResponse({"id": course_id})
