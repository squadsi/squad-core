LIST_SHORT_COURSES = "/api/short-course"


class B2BClient:
    def __init__(self, client, base):
        self._client = client
        self._base = base

    async def list(self):
        return (await self._client.get(self._base + LIST_SHORT_COURSES)).json()
