import httpx

from app.config import settings

SAVE_COURSE_CONTENT = "/api/courses/{courseId}/generated-content"


async def save(course_id, description):
    url = settings.b2b_api_base_url + SAVE_COURSE_CONTENT.replace("{courseId}", str(course_id))
    async with httpx.AsyncClient() as client:
        return (await client.post(url, json={"description": description})).json()
