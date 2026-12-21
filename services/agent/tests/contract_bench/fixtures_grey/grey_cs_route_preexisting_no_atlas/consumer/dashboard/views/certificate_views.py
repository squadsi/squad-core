import requests


def export_certificate_pdf(cert, auth_header):
    external_url = "https://core.example.com/v1/exportpdf"
    data = {"courseId": cert["course_id"], "userId": cert["user_id"]}
    headers = {"Authorization": auth_header} if auth_header else {}
    resp = requests.post(external_url, json=data, headers=headers, timeout=30)
    resp.raise_for_status()
    return resp.content
