import requests

LIST_SHORT_COURSES = "/api/short-courses"


def fetch(base):
    return requests.get(base + LIST_SHORT_COURSES).json()
