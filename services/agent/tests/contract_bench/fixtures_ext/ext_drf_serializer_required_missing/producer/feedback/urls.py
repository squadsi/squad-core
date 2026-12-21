from django.urls import path

from .views import create_feedback

urlpatterns = [path("api/feedback", create_feedback)]
