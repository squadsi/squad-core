import requests

BRANCHES = "/api/branches"


def cities(base):
    resp = requests.get(base + BRANCHES, timeout=5)
    return sorted({b["city"] for b in resp.json()})
