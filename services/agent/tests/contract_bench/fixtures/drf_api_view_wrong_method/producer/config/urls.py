from django.urls import path

from integrations import views

urlpatterns = [
    path("api/short-courses", views.short_courses_list),
]
