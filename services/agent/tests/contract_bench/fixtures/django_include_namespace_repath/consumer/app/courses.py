import requests


def detail(base, cid):
    return requests.get(f"{base}/api/v1/courses/{cid}/").json()
