COURSE_DETAIL = "/api/courses/{course_id}"


class Courses:
    def __init__(self, client, base):
        self._client = client
        self._base = base

    def get(self, cid):
        return self._client.get(self._base + COURSE_DETAIL.format(course_id=cid)).json()
