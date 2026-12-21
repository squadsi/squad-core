import requests

ENROLL = "/api/enrollments"


def _payload(student, course):
    return {"student_id": student, "course_id": course}


def enroll(base, student, course):
    return requests.post(base + ENROLL, json=_payload(student, course), timeout=5).json()
