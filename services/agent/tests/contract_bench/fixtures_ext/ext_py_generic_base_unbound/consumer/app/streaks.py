import requests

from app.config import settings

STREAKS = "/api/streaks"


def streaks():
    return requests.get(settings.api_base_url + STREAKS, timeout=5).json()
