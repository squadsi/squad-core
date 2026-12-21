from django.http import JsonResponse

# Where the SSO authorization server publishes its metadata (clients fetch it from the SSO host).
SSO_OAUTH_DISCOVERY = "/.well-known/oauth-authorization-server"


def protected_resource_metadata(request):
    return JsonResponse({"authorization_servers": [request.build_absolute_uri("/")],
                         "discovery_path": SSO_OAUTH_DISCOVERY})
