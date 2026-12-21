from django.urls import include, path
from rest_framework.routers import DefaultRouter

from .views import TagViewSet, UserViewSet, health

router = DefaultRouter()
router.register(r"users", UserViewSet)
router.register(r"tags", TagViewSet, basename="tag")

urlpatterns = [
    path("v1/", include(router.urls)),
    path("v1/health/", health),
]
