import requests

LIST_SHORT_COURSES = "/api/short-courses"


def fetch(base):
    payload = requests.get(base + LIST_SHORT_COURSES).json()
    if not isinstance(payload, list):
        raise ValueError("Could not load short courses")
    return payload
