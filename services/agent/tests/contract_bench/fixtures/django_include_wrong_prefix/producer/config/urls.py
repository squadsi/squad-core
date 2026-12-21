from django.urls import include, path

urlpatterns = [
    path("integration/", include("integrations.urls")),
]
