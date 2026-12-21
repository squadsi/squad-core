import requests

from app.config import settings

COHORTS = "/api/cohorts"


def fetch_cohorts():
    payload = requests.get(settings.academy_api_url + COHORTS, timeout=10).json()
    return [c["name"] for c in payload["data"]]
