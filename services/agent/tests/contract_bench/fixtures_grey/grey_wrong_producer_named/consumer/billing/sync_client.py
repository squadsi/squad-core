import requests
from django.conf import settings


def push_payment_sync(payload):
    resp = requests.post(settings.AUTH_API_URL + "/v1/payments/sync", json=payload, timeout=15)
    resp.raise_for_status()
    return resp.json()
