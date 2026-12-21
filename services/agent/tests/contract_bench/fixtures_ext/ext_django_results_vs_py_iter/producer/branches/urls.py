from django.urls import path

from .views import branch_list

urlpatterns = [
    path("api/branches", branch_list),
]
