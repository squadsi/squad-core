from django.urls import path

from . import views

urlpatterns = [
    path("short-courses", views.short_courses_list, name="short-courses"),
]
