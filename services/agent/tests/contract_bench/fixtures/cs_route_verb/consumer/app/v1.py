import httpx


class V1Client:
    def __init__(self, base):
        self._v1_base = base

    async def save(self, course_id, description):
        async with httpx.AsyncClient() as client:
            r = await client.post(f"{self._v1_base}/api/courses/{course_id}/generated-content",
                                  json={"description": description})
            return r.json()
