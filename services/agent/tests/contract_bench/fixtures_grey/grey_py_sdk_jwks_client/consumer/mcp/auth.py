import jwt
import requests
from django.conf import settings

AUTH_SERVER_JWKS = "/.well-known/jwks.json"
_CLIENTS = {}


def _discover_jwks_url(issuer):
    meta = requests.get(issuer.rstrip("/") + "/.well-known/oauth-authorization-server", timeout=5).json()
    return meta.get("jwks_uri") or (issuer.rstrip("/") + AUTH_SERVER_JWKS)


def _jwks_client():
    url = _discover_jwks_url(settings.TOKEN_ISSUERS[0])
    client = _CLIENTS.get(url)
    if client is None:
        client = jwt.PyJWKClient(url, cache_keys=True)
        _CLIENTS[url] = client
    return client
