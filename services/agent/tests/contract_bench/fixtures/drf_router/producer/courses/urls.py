from django.urls import include, path
from rest_framework.routers import DefaultRouter

from .views import CourseViewSet

router = DefaultRouter()
router.register(r"courses", CourseViewSet)

urlpatterns = [
    path("api/", include(router.urls)),
]
