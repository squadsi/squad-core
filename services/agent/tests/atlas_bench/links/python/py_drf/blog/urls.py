from django.urls import include, path
from rest_framework.routers import DefaultRouter

from .views import ArticleViewSet, CommentList, PingView, StatsView

router = DefaultRouter()
router.register(r"articles", ArticleViewSet)

urlpatterns = [
    path("", include(router.urls)),
    path("articles/<int:pk>/comments/", CommentList.as_view()),
    path("stats/", StatsView.as_view()),
    path("ping/", PingView.as_view()),
]
