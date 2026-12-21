import requests


def course(base, course_id):
    return requests.get(f"{base}/api/courses/{course_id}").json()
