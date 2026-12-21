import httpx

from app.config import settings

SAVE_CONTENT = "/api/courses/{courseId}/generated-content"


async def save_content(course_id: int, description: str):
    url = settings.b2b_api_base_url + SAVE_CONTENT.replace("{courseId}", str(course_id))
    async with httpx.AsyncClient() as client:
        r = await client.post(url, json={"description": description})
        r.raise_for_status()
        return r.json()
