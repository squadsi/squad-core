class B2BClient:
    def __init__(self, client, base_url):
        self._client = client
        self._base_url = base_url

    async def list_short_courses(self):
        r = await self._client.get(f"{self._base_url}/api/short-courses")
        return r.json()
