from fastapi import APIRouter
from pydantic import BaseModel

router = APIRouter(prefix="/api")


class WaitlistIn(BaseModel):
    email: str
    course_id: int
    source: str = "web"


@router.post("/waitlist")
async def join(body: WaitlistIn):
    return {"ok": True}
