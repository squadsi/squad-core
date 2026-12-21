from .endpoints import LIST_SHORT_COURSES


class B2BClient:
    def __init__(self, client, base_url):
        self._client = client
        self._base_url = base_url

    async def list_short_courses(self):
        response = await self._client.get(self._base_url + LIST_SHORT_COURSES)
        response.raise_for_status()
        return response.json()
