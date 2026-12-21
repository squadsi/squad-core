import requests


def save(base, course_id, text):
    return requests.post(f"{base}/api/courses/{course_id}/generated-content",
                         json={"desc": text}).json()
