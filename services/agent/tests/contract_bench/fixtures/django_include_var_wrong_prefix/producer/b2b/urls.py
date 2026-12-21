from django.urls import include, path

from integrations.urls import urlpatterns as integrations_api_urlpatterns

urlpatterns = [
    path("partner/", include(integrations_api_urlpatterns)),
]
