import requests


def save(base, course_id, description):
    return requests.post(f"{base}/api/courses/{course_id}/generated-content",
                         json={"description": description}).json()
