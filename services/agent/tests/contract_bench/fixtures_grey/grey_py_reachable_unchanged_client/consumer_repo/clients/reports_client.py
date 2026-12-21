import requests
from django.conf import settings


def fetch_summary(user_id):
    resp = requests.get(f"{settings.REPORTS_API_URL}/api/summary/{user_id}", timeout=10)
    resp.raise_for_status()
    return resp.json()
