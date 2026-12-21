from rest_framework.decorators import api_view

from core.responses import api_response
from .models import ShortCourse


@api_view(["GET"])
def short_courses(request):
    rows = [{"id": c.id, "name": c.name} for c in ShortCourse.objects.all()]
    return api_response(success=True, data=rows, message="ok")
