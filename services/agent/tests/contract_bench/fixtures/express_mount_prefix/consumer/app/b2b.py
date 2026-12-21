import requests


def fetch(base):
    return requests.get(base + "/api/short-courses").json()
