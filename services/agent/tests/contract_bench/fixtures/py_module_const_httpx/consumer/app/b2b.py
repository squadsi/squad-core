import httpx

from app.config import settings

LIST_SHORT_COURSES = "/api/short-courses"


async def list_courses():
    async with httpx.AsyncClient(base_url=settings.b2b_api_base_url) as client:
        r = await client.get(LIST_SHORT_COURSES)
        return r.json()
