from django.urls import re_path

from . import views

app_name = "courses"
urlpatterns = [
    re_path(r"^courses/(?P<course_id>[0-9]+)/$", views.course_detail, name="detail"),
]
