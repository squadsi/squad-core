import requests
from django.conf import settings

# POST on the core API host.
SERVICE_TOKEN_ISSUE = "/api/Authentication/token-service"


def _core_url(path):
    return settings.CORE_API_BASE_URL.rstrip("/") + path


def mint_service_token(session_token):
    resp = requests.post(
        _core_url(SERVICE_TOKEN_ISSUE),
        headers={"Authorization": f"Bearer {session_token}"},
        timeout=20,
    )
    resp.raise_for_status()
    return resp.json()
