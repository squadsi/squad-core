class B2BClient:
    def __init__(self, client, base):
        self._client = client
        self._base = base

    def _get(self, path, **kwargs):
        return self._client.get(self._base + path, **kwargs)

    def list_short_courses(self):
        return self._get("/api/short-courses").json()
