import httpx

LIST_SHORT_COURSES = "/api/short-courses"


class CatalogError(Exception):
    pass


def parse_courses(payload):
    if not isinstance(payload, list):
        raise CatalogError("Could not load short courses")
    return [{"id": str(c["id"]), "name": c["name"]} for c in payload]


class CatalogClient:
    def __init__(self, base_url: str):
        self._base_url = base_url.rstrip("/")

    async def list_courses(self):
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(self._base_url + LIST_SHORT_COURSES)
            resp.raise_for_status()
            return parse_courses(resp.json())
