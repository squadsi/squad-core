import httpx

WAITLIST = "/api/waitlist"


async def join(base, email, course_id):
    async with httpx.AsyncClient() as c:
        r = await c.post(base + WAITLIST, json={"email": email, "course_id": course_id})
        return r.json()
