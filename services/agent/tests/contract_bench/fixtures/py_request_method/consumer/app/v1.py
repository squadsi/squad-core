class V1Client:
    def __init__(self, http, base):
        self._http = http
        self._base = base

    def save(self, course_id, description):
        return self._http.request(
            "POST",
            f"{self._base}/api/courses/{course_id}/generated-content",
            json={"description": description},
        )
