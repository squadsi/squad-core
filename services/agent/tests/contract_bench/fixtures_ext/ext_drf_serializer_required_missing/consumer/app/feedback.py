import httpx

FEEDBACK = "/api/feedback"


async def send_feedback(base, course_id, stars, text):
    async with httpx.AsyncClient() as client:
        r = await client.post(base + FEEDBACK, json={"course_id": course_id, "stars": stars, "comment": text})
        return r.json()
