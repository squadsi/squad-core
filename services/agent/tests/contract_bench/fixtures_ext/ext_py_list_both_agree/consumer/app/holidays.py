import requests

HOLIDAYS = "/api/holidays"


def holiday_dates(base):
    payload = requests.get(base + HOLIDAYS, timeout=5).json()
    if not isinstance(payload, list):
        raise ValueError("bad holidays payload")
    return [h["date"] for h in payload]
