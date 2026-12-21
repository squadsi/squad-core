import requests

TAGS = "/api/tags"


def tag_names(base):
    payload = requests.get(base + TAGS, timeout=5).json()
    if isinstance(payload, list):
        rows = payload
    else:
        rows = payload.get("data") or []
    return [t["name"] for t in rows]
