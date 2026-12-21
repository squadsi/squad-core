from app.integrations.b2b import endpoints as ep


class B2BClient:
    def __init__(self, client, base_url):
        self._client = client
        self._base_url = base_url

    async def list_short_courses(self):
        response = await self._client.get(f"{self._base_url}{ep.LIST_SHORT_COURSES}")
        return response.json()
