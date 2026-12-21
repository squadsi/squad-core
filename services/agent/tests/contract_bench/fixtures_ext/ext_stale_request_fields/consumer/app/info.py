import requests

INFO = "/api/course-info"


def add_info(base, header, body):
    return requests.post(base + INFO, json={"header": header, "body": body}, timeout=5).json()
