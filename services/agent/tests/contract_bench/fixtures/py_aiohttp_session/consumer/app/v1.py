import aiohttp

V1_BASE = "https://v1.internal"


async def save(course_id: int, description: str):
    async with aiohttp.ClientSession() as session:
        async with session.post(
                f"{V1_BASE}/api/courses/{course_id}/generated-content",
                json={"description": description}) as resp:
            return await resp.json()
