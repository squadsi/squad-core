import httpx

LIST_SHORT_COURSES = "/api/short-courses"


class B2BClient:
    def __init__(self, base_url: str):
        self._base_url = base_url.rstrip("/")

    async def list_short_courses(self):
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.get(self._base_url + LIST_SHORT_COURSES)
            response.raise_for_status()
            return response.json()
