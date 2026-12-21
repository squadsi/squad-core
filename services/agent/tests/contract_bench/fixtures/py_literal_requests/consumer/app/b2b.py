import requests


def fetch_short_courses():
    return requests.get("/api/short-courses", timeout=5).json()
