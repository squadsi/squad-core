import requests
from django.conf import settings

SSO_OAUTH_REGISTER = "/oauth/register"


def register_client(redirect_uri):
    url = settings.SSO_ISSUER.rstrip("/") + SSO_OAUTH_REGISTER
    resp = requests.post(url, json={"redirect_uris": [redirect_uri]}, timeout=10)
    resp.raise_for_status()
    return resp.json()["client_id"]
