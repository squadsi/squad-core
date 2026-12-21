from django.urls import path

from . import views

urlpatterns = [
    path("api/short-courses", views.short_courses),
]
