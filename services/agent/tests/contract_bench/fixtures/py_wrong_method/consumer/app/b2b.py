import requests

BASE = "https://b2b.internal"


def fetch():
    return requests.post(BASE + "/api/short-courses", json={}).json()
