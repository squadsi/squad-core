import requests

BASE_URL = "https://b2b.internal"


def fetch():
    url = BASE_URL + "/api/short-courses"
    resp = requests.get(url, timeout=5)
    return resp.json()
