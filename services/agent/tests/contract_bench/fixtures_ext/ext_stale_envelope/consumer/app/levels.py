import requests

LEVELS = "/api/levels"


def level_names(base):
    payload = requests.get(base + LEVELS, timeout=5).json()
    return [lv["name"] for lv in payload["data"]]
